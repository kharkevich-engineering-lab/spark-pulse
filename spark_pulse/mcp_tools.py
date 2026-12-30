"""The MCP tool catalogue: one row per tool, each naming the REST call it is.

Every tool is a request against this app's own REST API, so MCP behaviour is
REST behaviour by construction — a fix to an endpoint is a fix to its tool,
and there is no second implementation to drift. A row says how the tool's
arguments become that request: which go into the path, which into the query
string, and which make up the body.

The table is the whole surface. ``tests/test_mcp_coverage.py`` holds it to the
router: every REST route is either named by a tool here or listed in
``EXCLUDED_ROUTES`` with the reason it is not, so a route added without a tool
fails a test instead of quietly being missing from MCP.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote

# ── Schema helpers ───────────────────────────────────────────────────────────


def _s(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **extra}


def _i(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": description, **extra}


def _n(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "number", "description": description, **extra}


def _b(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": description, **extra}


def _o(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "object", "description": description, **extra}


def _strings(description: str) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}, "description": description}


RUN_ID = _s("Run (deployment) id, as list_deployments reports it")
RECIPE_ID = _s("Recipe id, as list_recipes reports it (e.g. bundled/qwen3.8-27b)")
MODEL_ID = _s("Hugging Face model id, e.g. Qwen/Qwen3-8B")
IMAGE_REF = _s("Image reference, e.g. ghcr.io/org/vllm:0.1.0")
NODE_ID = _s("Node id, as list_nodes reports it")
HISTORY_WINDOW: dict[str, Any] = {
    "type": "integer",
    "minimum": 10,
    "maximum": 30 * 86400,
    "description": "Seconds of history, up to 30 days (default 3600)",
}
#: How the three history tools answer a window longer than the live hour.
POINTS = (
    "Up to an hour is the readings themselves. A longer window, up to 30 days, "
    "is points of `step_seconds`, each a mean with its `low` and `peak`"
)
NODE_ADDRESSES = _strings(
    "Node addresses (list_nodes' `address`), head first. Empty lets the "
    "control plane choose: the schedulable node where the run fits, with "
    "the model and image already there unless another has clearly more room, "
    "then the most memory left, the control node on a tie. The answer's "
    "`placement` says which node and why. Name a node to place it yourself. "
    "A recipe that needs several nodes, or a tensor/pipeline parallel size "
    "above one, is not spread for you: name the nodes"
)
TARGET_NODES = _strings("Node addresses (list_nodes' `address`) to act on")
REVISION = _s("Revision: a branch, tag or commit sha")
SSH_USER = _s("SSH user for the nodes, when the registry does not record one")
COLLECTION = _s("Collection name, as list_oci_collections reports it")
REGISTRY = _s("OCI registry name, as list_oci_registries reports it")
VERSION_TAG = _s("Collection version tag; the newest when omitted")

#: The knobs a plan, a pre-flight, a create and a scheduled deploy share.
DEPLOY_PROPERTIES: dict[str, Any] = {
    "recipe_id": RECIPE_ID,
    "engine": _s(
        "Engine by name, overriding the recipe's; list_engines says which exist"
    ),
    "variant": _s("Engine variant, e.g. default"),
    "model": _s("Model id overriding the recipe's"),
    "params": _o(
        'Recipe parameter overrides, e.g. {"port": 8001, '
        '"gpu_memory_utilization": 0.8}. A port given here is pinned; '
        "otherwise a free one is chosen"
    ),
    "extra_args": _strings("Extra engine arguments appended to the command"),
    "nodes": NODE_ADDRESSES,
}


# ── The row ──────────────────────────────────────────────────────────────────

_PLACEHOLDER = re.compile(r"\{(\w+)(:path)?\}")


@dataclass(frozen=True)
class Tool:
    """One MCP tool and the REST request it makes.

    ``path`` holds ``{arg}`` placeholders (``{arg:path}`` keeps slashes, for
    the routes declared ``:path``), or is a callable choosing between two
    routes. Arguments named in ``query`` go to the query string — a list is
    joined with commas, the form the REST API's ``nodes=`` takes. ``body``
    says what is sent as JSON: ``"rest"`` the arguments left over after the
    path and the query, ``None`` nothing, the name of one argument that
    argument's value, or a callable building it.
    """

    name: str
    title: str
    description: str
    method: str
    path: str | Callable[[dict[str, Any]], str]
    properties: dict[str, Any] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    query: tuple[str, ...] = ()
    body: str | Callable[[dict[str, Any]], Any] | None = "rest"
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False
    #: Seconds the call may take before the tool answers that it is still
    #: running. The work itself is not abandoned — see ``mcp_http``.
    timeout: float = 60.0
    #: The REST routes this tool speaks for, as ``METHOD /api/...`` templates
    #: — what the coverage test matches against the router. Derived from
    #: ``method`` and ``path`` when the path is a string.
    routes: tuple[str, ...] = ()

    @property
    def input_schema(self) -> dict[str, Any]:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": self.properties,
            "additionalProperties": False,
        }
        if self.required:
            schema["required"] = list(self.required)
        return schema

    @property
    def annotations(self) -> dict[str, Any]:
        notes: dict[str, Any] = {
            "title": self.title,
            "readOnlyHint": self.read_only,
            "openWorldHint": self.open_world,
        }
        if not self.read_only:
            notes["destructiveHint"] = self.destructive
            notes["idempotentHint"] = self.idempotent
        return notes

    def definition(self) -> dict[str, Any]:
        """The tool as ``tools/list`` reports it."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": self.annotations,
        }

    def route_templates(self) -> tuple[str, ...]:
        if self.routes:
            return self.routes
        assert isinstance(self.path, str), f"{self.name} needs explicit routes"
        return (f"{self.method} /api{self.path}",)

    def request(self, args: dict[str, Any]) -> tuple[str, str, dict, Any]:
        """``(method, path, query, body)`` for these (already valid) arguments."""
        used: set[str] = set()
        template = self.path(args) if callable(self.path) else self.path

        def fill(match: re.Match[str]) -> str:
            name, keep_slashes = match.group(1), bool(match.group(2))
            used.add(name)
            value = str(args[name])
            unsafe_path_value(name, value, keep_slashes=keep_slashes)
            return quote(value, safe="/" if keep_slashes else "")

        path = _PLACEHOLDER.sub(fill, template)

        query: dict[str, Any] = {}
        for name in self.query:
            used.add(name)
            value = args.get(name)
            if value is None:
                continue
            if isinstance(value, list):
                value = ",".join(str(v) for v in value)
            elif isinstance(value, bool):
                value = "true" if value else "false"
            query[name] = value

        body: Any = None
        if callable(self.body):
            body = self.body(args)
        elif self.body == "rest":
            body = {k: v for k, v in args.items() if k not in used and v is not None}
        elif self.body is not None:
            body = args.get(self.body)
        return self.method, path, query, body


class UnsafePathArgument(ValueError):
    """A path argument that would take the request to another route."""


def unsafe_path_value(name: str, value: str, *, keep_slashes: bool) -> None:
    """Refuse a value that would leave its route.

    The call is an in-process request, and httpx collapses ``.``/``..``
    segments before it goes out while the ASGI transport decodes ``%2F`` back
    into a slash. So ``recipe_id="../../oauth/grants/x"`` would reach a route
    MCP leaves out on purpose, as the internal caller, past the tool's own
    annotations. A placeholder that is one segment cannot hold a slash at all;
    a ``:path`` one may, but none of its segments may be a dot segment, and
    neither may contain a backslash or a percent-encoded separator.
    """
    if not keep_slashes and "/" in value:
        raise UnsafePathArgument(f"{name} cannot contain '/'")
    segments = value.split("/") if keep_slashes else [value]
    if any(segment in (".", "..") for segment in segments):
        raise UnsafePathArgument(f"{name} cannot contain '.' or '..' segments")
    lowered = value.lower()
    if "\\" in value or "%2f" in lowered or "%2e" in lowered or "%5c" in lowered:
        raise UnsafePathArgument(f"{name} cannot contain encoded separators")


# ── The catalogue ────────────────────────────────────────────────────────────


def _either(with_arg: str, when: str, otherwise: str) -> Callable[[dict], str]:
    """A path that depends on whether one optional argument was given."""

    def choose(args: dict[str, Any]) -> str:
        return when if args.get(with_arg) else otherwise

    return choose


TOOLS: list[Tool] = [
    # ── The control plane ────────────────────────────────────────────────
    Tool(
        "get_config",
        "Feature flags",
        "Which features this control plane has on (benchmarking, MCP, auth) "
        "and its version",
        "GET",
        "/config",
        read_only=True,
    ),
    Tool(
        "get_control_plane_health",
        "Control plane health",
        "Whether this control plane is working: the database, each background "
        "loop (when it last passed, its last error), the control node's own "
        "agent and the scheduler. `status` is ok or degraded and `problems` "
        "names what is wrong",
        "GET",
        "/health",
        read_only=True,
    ),
    Tool(
        "get_settings",
        "Read settings",
        "Every setting: the editable ones, the environment block (reported, "
        "not editable) and the derived cluster block",
        "GET",
        "/settings",
        read_only=True,
    ),
    Tool(
        "get_update",
        "Check for a newer release",
        "The running version of the control plane and the newest release on "
        "PyPI. `update_available` is null when that is not known: the check "
        "is off, PyPI could not be asked, or this is a dev build",
        "GET",
        "/update",
        read_only=True,
    ),
    Tool(
        "get_upgrade",
        "Read the upgrade plan",
        "Whether the control plane can upgrade itself and to what, the reasons "
        "when it cannot, the work a restart would end, and the last attempt "
        "with its step and result",
        "GET",
        "/update/upgrade",
        read_only=True,
    ),
    Tool(
        "update_settings",
        "Change settings",
        "Change editable settings. `changes` is a partial settings object with "
        'the keys get_settings reports as editable, e.g. {"benchmarking_enabled": '
        'true} or {"memory": {"compact_before_launch": true}}. A nested block '
        "(docker, memory, mod, doctor, models, image_registry) is merged onto "
        "what is stored: only the keys you give are written, the rest stay. "
        "Lists are replaced whole and null is a value (no limit), never a "
        "removal. To go back to the default, name the keys in `unset`, e.g. "
        '{"unset": ["docker.memory_limit_gb"]}: the stored key is removed and '
        "the packaged default (or the engine's own) applies again. Anything "
        "outside the allowlist is refused",
        "PUT",
        "/settings",
        properties={"changes": _o("Settings to change")},
        required=("changes",),
        body="changes",
        idempotent=True,
    ),
    Tool(
        "get_secrets",
        "Read secrets (masked)",
        "Which secrets are set. Values come back masked, never in clear",
        "GET",
        "/settings/secrets",
        read_only=True,
    ),
    Tool(
        "set_secret",
        "Set a secret",
        "Store a secret (today: hf_token, the Hugging Face token). The value "
        "passes through this conversation, so prefer setting it in the UI "
        "when that matters",
        "PUT",
        "/settings/secrets",
        properties={
            "key": _s("Which secret", enum=["hf_token"]),
            "value": _s("The secret's value; empty clears it"),
        },
        required=("key", "value"),
        body=lambda args: {args["key"]: args["value"]},
        idempotent=True,
    ),
    Tool(
        "delete_secret",
        "Delete a secret",
        "Remove a stored secret",
        "DELETE",
        "/settings/secrets/{key}",
        properties={"key": _s("Which secret", enum=["hf_token"])},
        required=("key",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    # ── Recipes ──────────────────────────────────────────────────────────
    Tool(
        "list_recipes",
        "List recipes",
        "Every recipe (bundled, custom and installed from OCI collections), "
        "each with `fit` (runs · unknown · wont_run on this fleet) and "
        "`serves` (chat, embedding, image, video, speech, transcription, "
        "music or decision)",
        "GET",
        "/recipes",
        read_only=True,
    ),
    Tool(
        "get_recipe",
        "Get a recipe",
        "One recipe in full: model, engines it runs on, parameters, mods, "
        "`fit` and `serves`",
        "GET",
        "/recipes/{recipe_id:path}",
        properties={"recipe_id": RECIPE_ID},
        required=("recipe_id",),
        read_only=True,
    ),
    Tool(
        "validate_recipe",
        "Validate recipe YAML",
        "Check recipe YAML with the same parser a deploy uses, without saving it",
        "POST",
        "/custom-files/recipes/validate",
        properties={"content": _s("The recipe as YAML")},
        required=("content",),
        read_only=True,
    ),
    Tool(
        "list_custom_recipes",
        "List custom recipes",
        "The recipes written on this control plane (custom/…)",
        "GET",
        "/custom-files/recipes/list",
        read_only=True,
    ),
    Tool(
        "get_custom_recipe",
        "Read a custom recipe",
        "A custom recipe's YAML",
        "GET",
        "/custom-files/recipes/{recipe_id:path}",
        properties={"recipe_id": _s("Custom recipe id, e.g. custom/my-recipe")},
        required=("recipe_id",),
        read_only=True,
    ),
    Tool(
        "save_custom_recipe",
        "Write a custom recipe",
        "Create or replace a custom recipe from YAML. Validate it first with "
        "validate_recipe",
        "PUT",
        "/custom-files/recipes/{recipe_id:path}",
        properties={
            "recipe_id": _s("Custom recipe id, e.g. custom/my-recipe"),
            "content": _s("The recipe as YAML"),
            "create": _b("Refuse, with 409, when a recipe of that id exists"),
        },
        query=("create",),
        required=("recipe_id", "content"),
        idempotent=True,
    ),
    Tool(
        "delete_custom_recipe",
        "Delete a custom recipe",
        "Remove a custom recipe file",
        "DELETE",
        "/custom-files/recipes/{recipe_id:path}",
        properties={"recipe_id": _s("Custom recipe id, e.g. custom/my-recipe")},
        required=("recipe_id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "get_recipe_customization",
        "Read a recipe customization",
        "The saved overrides applied on top of a recipe, if any",
        "GET",
        "/recipes/customize/{recipe_id:path}",
        properties={"recipe_id": RECIPE_ID},
        required=("recipe_id",),
        read_only=True,
    ),
    Tool(
        "save_recipe_customization",
        "Customize a recipe",
        "Save overrides applied whenever this recipe is deployed (the same "
        "object the recipe page's Customize dialog writes)",
        "PUT",
        "/recipes/customize/{recipe_id:path}",
        properties={
            "recipe_id": RECIPE_ID,
            "customization": _o('The overrides, e.g. {"params": {...}}'),
        },
        required=("recipe_id", "customization"),
        body="customization",
        idempotent=True,
    ),
    Tool(
        "delete_recipe_customization",
        "Reset a recipe customization",
        "Drop a recipe's saved overrides",
        "DELETE",
        "/recipes/customize/{recipe_id:path}",
        properties={"recipe_id": RECIPE_ID},
        required=("recipe_id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    # ── Mods ─────────────────────────────────────────────────────────────
    Tool(
        "list_mods",
        "List mods",
        "Every mod a recipe can name",
        "GET",
        "/mods",
        read_only=True,
    ),
    Tool(
        "get_mod",
        "Get a mod",
        "One mod and its files",
        "GET",
        "/mods/{mod_id}",
        properties={"mod_id": _s("Mod id, as list_mods reports it")},
        required=("mod_id",),
        read_only=True,
    ),
    Tool(
        "list_custom_mods",
        "List custom mods",
        "The mods written on this control plane",
        "GET",
        "/custom-files/mods/list",
        read_only=True,
    ),
    Tool(
        "get_custom_mod",
        "Read a custom mod",
        "A custom mod's files",
        "GET",
        "/custom-files/mods/{mod_id:path}",
        properties={"mod_id": _s("Custom mod id, e.g. custom/my-mod")},
        required=("mod_id",),
        read_only=True,
    ),
    Tool(
        "save_custom_mod",
        "Write a custom mod",
        "Create a custom mod from its files, or write them into one that exists; "
        "on_existing says what happens to its other files",
        "PUT",
        "/custom-files/mods/{mod_id:path}",
        properties={
            "mod_id": _s("Custom mod id, e.g. custom/my-mod"),
            "files": _o('File name to content, e.g. {"run.sh": "#!/bin/sh\\n…"}'),
            "on_existing": _s(
                "A mod of that name: merge (default) keeps its other files, "
                "replace drops them, refuse answers 409"
            ),
        },
        query=("on_existing",),
        required=("mod_id", "files"),
        body="files",
        idempotent=True,
    ),
    Tool(
        "delete_custom_mod",
        "Delete a custom mod",
        "Remove a custom mod",
        "DELETE",
        "/custom-files/mods/{mod_id:path}",
        properties={"mod_id": _s("Custom mod id, e.g. custom/my-mod")},
        required=("mod_id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    # ── OCI collections ──────────────────────────────────────────────────
    Tool(
        "list_oci_registries",
        "List OCI registries",
        "The registries recipe collections come from (credentials masked)",
        "GET",
        "/oci/registries",
        read_only=True,
    ),
    Tool(
        "add_oci_registry",
        "Add an OCI registry",
        "Add a registry to fetch recipe collections from",
        "POST",
        "/oci/registries",
        properties={
            "name": _s("A name for it"),
            "url": _s("Registry URL, e.g. ghcr.io/org"),
            "enabled": _b("Whether it is used (default true)"),
            "default": _b("Make it the default registry"),
            "auth": _o('Credentials, e.g. {"username": …, "password": …}'),
        },
        required=("name", "url"),
    ),
    Tool(
        "update_oci_registry",
        "Change an OCI registry",
        "Change a registry's url, enabled, default or auth",
        "PUT",
        "/oci/registries/{name}",
        properties={"name": REGISTRY, "changes": _o("Fields to change")},
        required=("name", "changes"),
        body="changes",
        idempotent=True,
    ),
    Tool(
        "delete_oci_registry",
        "Remove an OCI registry",
        "Remove a registry; recipes already installed from it stay",
        "DELETE",
        "/oci/registries/{name}",
        properties={"name": REGISTRY},
        required=("name",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "test_oci_registry",
        "Test an OCI registry",
        "Try to reach a registry with its configured credentials",
        "GET",
        "/oci/registries/{name}/test-connection",
        properties={"name": REGISTRY},
        required=("name",),
        read_only=True,
        open_world=True,
    ),
    Tool(
        "list_oci_registry_versions",
        "List collection versions",
        "The version tags a registry offers",
        "GET",
        "/oci/registries/{name}/versions",
        properties={"name": REGISTRY},
        required=("name",),
        read_only=True,
        open_world=True,
    ),
    Tool(
        "list_oci_collections",
        "List collections",
        "The recipe collections the registries offer",
        "GET",
        "/oci/collections",
        properties={"registry": REGISTRY, "version": VERSION_TAG},
        query=("registry", "version"),
        read_only=True,
        open_world=True,
    ),
    Tool(
        "list_collection_recipes",
        "List a collection's recipes",
        "The recipes one collection offers",
        "GET",
        "/oci/collections/{name}/recipes",
        properties={"name": COLLECTION, "version": VERSION_TAG, "registry": REGISTRY},
        required=("name",),
        query=("version", "registry"),
        read_only=True,
        open_world=True,
    ),
    Tool(
        "get_collection_state",
        "Collection install state",
        "Per recipe of a collection: not_installed · installed · update · "
        "local_edits · removed, and the action each allows",
        "GET",
        "/oci/collections/{name}/state",
        properties={"name": COLLECTION, "registry": REGISTRY},
        required=("name",),
        query=("registry",),
        read_only=True,
        open_world=True,
    ),
    Tool(
        "apply_collection",
        "Install or update collection recipes",
        "Install or update the named recipes of a collection, one result each. "
        "A locally edited recipe is skipped unless overwrite_local",
        "POST",
        "/oci/collections/{name}/apply",
        properties={
            "name": COLLECTION,
            "recipes": _strings(
                "Recipe names, as list_collection_recipes reports them"
            ),
            "version": VERSION_TAG,
            "registry": REGISTRY,
            "overwrite_local": _b("Replace a recipe even if it was edited here"),
        },
        required=("name", "recipes"),
        open_world=True,
        timeout=300,
    ),
    Tool(
        "install_collection",
        "Install a whole collection",
        "Install every recipe of a collection",
        "POST",
        "/oci/install",
        properties={"name": COLLECTION, "version": VERSION_TAG, "registry": REGISTRY},
        required=("name",),
        open_world=True,
        timeout=300,
    ),
    Tool(
        "install_oci_recipe",
        "Install one OCI recipe",
        "Install a single recipe from a collection",
        "POST",
        "/oci/recipes/install",
        properties={
            "collection": COLLECTION,
            "recipe": _s("Recipe name within the collection"),
            "version": VERSION_TAG,
            "registry": REGISTRY,
            "overwrite": _b("Replace an existing file"),
        },
        required=("collection", "recipe"),
        open_world=True,
        timeout=300,
    ),
    Tool(
        "update_oci_recipe",
        "Update one OCI recipe",
        "Update an installed recipe to its collection's newest version",
        "POST",
        "/oci/recipes/update/{recipe_name}",
        properties={
            "recipe_name": _s("Installed recipe name"),
            "collection": COLLECTION,
            "version": VERSION_TAG,
            "registry": REGISTRY,
        },
        required=("recipe_name",),
        open_world=True,
        timeout=300,
    ),
    Tool(
        "uninstall_oci_recipe",
        "Uninstall an OCI recipe",
        "Remove a recipe installed from a collection",
        "DELETE",
        "/oci/recipes/{recipe_name}",
        properties={"recipe_name": _s("Installed recipe name")},
        required=("recipe_name",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "check_oci_updates",
        "Check for recipe updates",
        "Which installed recipes have a newer version in their collection",
        "GET",
        "/oci/check",
        properties={"collection": COLLECTION, "registry": REGISTRY},
        query=("collection", "registry"),
        read_only=True,
        open_world=True,
    ),
    Tool(
        "apply_oci_updates",
        "Apply recipe updates",
        "Apply updates check_oci_updates found. `updates` is that list (or a "
        "subset of it)",
        "POST",
        "/oci/update",
        properties={
            "updates": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Updates, as check_oci_updates reports them",
            },
            "overwrite_local": _b("Replace recipes edited here too"),
        },
        required=("updates",),
        open_world=True,
        timeout=300,
    ),
    Tool(
        "list_oci_recipe_meta",
        "Installed OCI recipe metadata",
        "Where each installed OCI recipe came from: collection, version, digest",
        "GET",
        "/oci/recipes/meta",
        read_only=True,
    ),
    Tool(
        "get_oci_recipe_meta",
        "One OCI recipe's metadata",
        "Where one installed OCI recipe came from",
        "GET",
        "/oci/recipes/meta/{recipe_name}",
        properties={"recipe_name": _s("Installed recipe name")},
        required=("recipe_name",),
        read_only=True,
    ),
    Tool(
        "get_oci_auto_update",
        "Read recipe auto-update",
        "Whether recipe auto-update is on, and whether it replaces local edits",
        "GET",
        "/oci/auto-update/settings",
        read_only=True,
    ),
    Tool(
        "set_oci_auto_update",
        "Change recipe auto-update",
        "Turn recipe auto-update on or off",
        "PUT",
        "/oci/auto-update/settings",
        properties={
            "enabled": _b("Whether recipes are updated automatically"),
            "overwrite_local": _b("Whether an update replaces local edits"),
        },
        idempotent=True,
    ),
    Tool(
        "run_oci_auto_update",
        "Run recipe auto-update now",
        "Run the recipe auto-update once, now, whether or not it is switched on",
        "POST",
        "/oci/auto-update/run",
        body=None,
        open_world=True,
        timeout=300,
    ),
    Tool(
        "clear_oci_cache",
        "Clear the collection cache",
        "Drop cached collection pulls, so the next read fetches again",
        "POST",
        "/oci/cache/clear",
        body=None,
        idempotent=True,
    ),
    # ── Engines ──────────────────────────────────────────────────────────
    Tool(
        "list_engines",
        "List engines",
        "Serving engines and their variants: capabilities, image ref and "
        "digest, platforms, enabled or not",
        "GET",
        "/engines",
        read_only=True,
    ),
    Tool(
        "get_engine",
        "Get an engine",
        "One engine variant's spec in full",
        "GET",
        _either("variant", "/engines/{engine}/{variant}", "/engines/{engine}"),
        properties={
            "engine": _s("Engine name, e.g. vllm"),
            "variant": _s("Variant; the default when omitted"),
        },
        required=("engine",),
        read_only=True,
        routes=("GET /api/engines/{engine}", "GET /api/engines/{engine}/{variant}"),
    ),
    Tool(
        "refresh_engines",
        "Refresh the engine index",
        "Fetch the configured engine indexes again now",
        "POST",
        "/engines/refresh",
        body=None,
        idempotent=True,
        open_world=True,
        timeout=120,
    ),
    Tool(
        "render_launch",
        "Render launch scripts",
        "Dry run: the per-rank launch command a recipe would get on an engine",
        "POST",
        "/engines/render",
        properties={
            **DEPLOY_PROPERTIES,
            "nodes": _strings("Node hosts, head first. Empty means solo"),
            "solo": _b("Force a single-node render"),
        },
        required=("recipe_id",),
        read_only=True,
    ),
    # ── Runs ─────────────────────────────────────────────────────────────
    Tool(
        "list_deployments",
        "List runs",
        "Every run, live and finished. `phase` is the one state to read "
        "(queued · pulling · starting · running · stopping · stopped · "
        "deleting · error · unknown); `serves` is what it was started as",
        "GET",
        "/deployments",
        read_only=True,
    ),
    Tool(
        "get_deployment",
        "Get a run",
        "One run, probed now: phase, ranks and their nodes, port, endpoint, "
        "error message",
        "GET",
        "/deployments/{id}",
        properties={"id": RUN_ID},
        required=("id",),
        read_only=True,
    ),
    Tool(
        "plan_deployment",
        "Plan a run",
        "Dry run a deploy without starting anything: engine, image, model "
        "and whether it is downloaded, mods, the port, the rendered command, "
        "the memory budget per node and warnings. With no `nodes` the answer "
        "carries `placement`: the node the run would go to, why, and each "
        "candidate's figures; send that node to create_deployment",
        "POST",
        "/deployments/plan",
        properties={
            **DEPLOY_PROPERTIES,
            "allow_missing_model": _b(
                "Plan even when the model is not downloaded (default true)"
            ),
            "skip_memory_fit": _b(
                "Start even though the weights alone are more than a node has "
                "(the refusal names the figures). Never needed for a run that "
                "fits or that offloads to system memory"
            ),
        },
        required=("recipe_id",),
        read_only=True,
        timeout=300,
    ),
    Tool(
        "plan_kubernetes",
        "Render as Kubernetes",
        "The same run rendered as Kubernetes manifests, never applied, with "
        "findings for what the manifests needed that the run does not say",
        "POST",
        "/deployments/plan/kubernetes",
        properties={
            **DEPLOY_PROPERTIES,
            "allow_missing_model": _b("Plan even when the model is not downloaded"),
            "hf_cache": _s("How the HF cache reaches a pod: pvc or hostPath"),
        },
        required=("recipe_id",),
        read_only=True,
        timeout=300,
    ),
    Tool(
        "run_preflight",
        "Pre-flight check",
        "Check every node a deploy would touch: image, GPU, memory budget, "
        "ports, fabric, disk. Verdict ready · slow (bytes must move first) · "
        "blocked, with each check's reason. With no nodes named it checks the "
        "node the plan and the create would choose (the one with room)",
        "POST",
        "/preflight/run",
        properties={
            **DEPLOY_PROPERTIES,
            "name": _s("Run name"),
            "allow_missing_model": _b("Check even when the model is not downloaded"),
            "skip_memory_fit": _b(
                "Start even though the weights alone are more than a node has "
                "(the refusal names the figures). Never needed for a run that "
                "fits or that offloads to system memory"
            ),
        },
        required=("recipe_id",),
        read_only=True,
        timeout=300,
    ),
    Tool(
        "create_deployment",
        "Start a run",
        "Deploy a recipe. With no `nodes` it goes to the node with room, not "
        "always the control node, and the answer and the run's record carry "
        "`placement` (which node and why); it is refused with each node's "
        "figure when it fits nowhere. Runs the pre-flight first and refuses a blocked one "
        "(the error carries each failed check). A model that is not "
        "downloaded is refused with `missing_model`; schedule_deployment "
        "downloads it and deploys when it lands. Returns at once; poll "
        "get_deployment until `phase` is running or error",
        "POST",
        "/deployments",
        properties={
            **DEPLOY_PROPERTIES,
            "name": _s("Run name; the recipe id when omitted"),
            "allow_missing_model": _b(
                "Start even though the model is not downloaded (the engine "
                "then fetches it itself)"
            ),
            "skip_preflight": _b("Skip the pre-flight gate"),
            "skip_memory_fit": _b(
                "Start even though the weights alone are more than a node has "
                "(the refusal names the figures). Never needed for a run that "
                "fits or that offloads to system memory"
            ),
        },
        required=("recipe_id",),
        timeout=300,
    ),
    Tool(
        "stop_deployment",
        "Stop a run",
        "Stop a live run; its record stays as history. A run that has already "
        "ended is left as it is (`noop: true`), so asking again is safe. "
        "Returns as soon as the intent is recorded; the reconciler converges "
        "the nodes and `phase` says when it has. To clear a run's record, "
        "use remove_deployment",
        "DELETE",
        "/deployments/{id}",
        properties={"id": RUN_ID},
        required=("id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "remove_deployment",
        "Remove a run",
        "Delete a run's record and history, stopping its containers first when "
        "it is still live. Cannot be undone, and asking twice answers that the "
        "run is not found. Returns as soon as the intent is recorded; the "
        "record goes once every rank is confirmed gone",
        "DELETE",
        "/deployments/{id}",
        properties={
            "id": RUN_ID,
            "remove": {
                "type": "boolean",
                "enum": [True],
                "description": "Must be true: confirms the record is deleted",
            },
        },
        required=("id", "remove"),
        query=("remove",),
        body=None,
        destructive=True,
    ),
    Tool(
        "get_deployment_logs",
        "Run logs",
        "The last lines of a run's engine log",
        "GET",
        "/deployments/{id}/logs",
        properties={
            "id": RUN_ID,
            "lines": _i("How many lines (default 200)", minimum=1),
        },
        required=("id",),
        query=("lines",),
        read_only=True,
    ),
    Tool(
        "get_deployment_events",
        "Run events",
        "A run's timeline, newest first: pulls, launches, readiness, errors",
        "GET",
        "/deployments/{id}/events",
        properties={
            "id": RUN_ID,
            "limit": _i("How many events (default 200)", minimum=1),
            "before": _s("Only events before this event_id, to page back"),
        },
        required=("id",),
        query=("limit", "before"),
        read_only=True,
    ),
    Tool(
        "get_deployment_metrics",
        "Run engine metrics",
        "The engine's own metrics: token throughput, requests, KV cache. "
        "`available` false says why there are none. " + POINTS,
        "GET",
        "/deployments/{id}/metrics",
        properties={"id": RUN_ID, "window": HISTORY_WINDOW},
        required=("id",),
        query=("window",),
        read_only=True,
    ),
    Tool(
        "list_scheduled_deploys",
        "List scheduled runs",
        "Runs waiting for their model download to finish",
        "GET",
        "/scheduled-deploys",
        properties={"active_only": _b("Only the ones still waiting")},
        query=("active_only",),
        read_only=True,
    ),
    Tool(
        "get_scheduled_deploy",
        "Get a scheduled run",
        "One scheduled run and its download",
        "GET",
        "/scheduled-deploys/{entry_id}",
        properties={"entry_id": _s("Scheduled entry id")},
        required=("entry_id",),
        read_only=True,
    ),
    Tool(
        "schedule_deployment",
        "Download, then run",
        "Start the model's download and deploy this request when it finishes. "
        "Same arguments as create_deployment, plus the download's source and "
        "revision",
        "POST",
        "/scheduled-deploys",
        properties={
            **DEPLOY_PROPERTIES,
            "name": _s("Run name"),
            "source": _s("Model source name (default: the first configured)"),
            "revision": REVISION,
            "skip_memory_fit": _b(
                "Deploy even though the weights alone are more than a node has; "
                "a refusal is reported now, when the schedule is made"
            ),
        },
        required=("recipe_id",),
        open_world=True,
        timeout=300,
    ),
    Tool(
        "cancel_scheduled_deploy",
        "Cancel a scheduled run",
        "Cancel a scheduled run, and its download unless cancel_download is false",
        "DELETE",
        "/scheduled-deploys/{entry_id}",
        properties={
            "entry_id": _s("Scheduled entry id"),
            "cancel_download": _b("Also cancel the download (default true)"),
        },
        required=("entry_id",),
        query=("cancel_download",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    # ── Benchmarks ───────────────────────────────────────────────────────
    Tool(
        "list_benchmarks",
        "List benchmarks",
        "Every benchmark, newest first. Each has a view: its kind, whether it "
        "is measuring, failed (with the reason), measured nothing or measured, "
        "the headline figure and the figures with the direction of each "
        "(higher or lower is better), and the change against the previous "
        "benchmark of the same recipe, engine, node count and settings",
        "GET",
        "/benchmarks",
        read_only=True,
    ),
    Tool(
        "check_model",
        "Check a model",
        "Check that a running model works: one small, safe request for what "
        "the run serves (a short chat, a vector, a typed question, a picture, "
        "a spoken phrase, a transcribed clip). Answers with a verdict: works; "
        "looks_wrong (it answered, but with empty text, a zero vector, "
        "an undecodable picture or silent audio, with the reason); or failed "
        "with the engine's own error. Time to the first token, the total time "
        "and tokens a second are there where they exist, and null where they "
        "do not. Video and music runs are refused. Needs the playground turned "
        "on (get_config)",
        "POST",
        "/playground/{run_id}/check",
        properties={"run_id": RUN_ID},
        required=("run_id",),
    ),
    Tool(
        "get_benchmark",
        "Get a benchmark",
        "One benchmark in full: its view, the settings it asked for, and for a "
        "chat benchmark the speed against users, the first-token time against "
        "prompt length and the table of tests",
        "GET",
        "/benchmarks/{id}",
        properties={"id": _s("Benchmark id")},
        required=("id",),
        read_only=True,
    ),
    Tool(
        "latest_benchmarks_by_recipe",
        "Latest benchmark per recipe",
        "The newest benchmark result for each recipe, keyed by recipe id; a "
        "recipe measured on a second engine has that result too, keyed "
        "<recipe id>@<engine>",
        "GET",
        "/benchmarks/latest-by-recipe",
        read_only=True,
    ),
    Tool(
        "list_recipe_benchmarks",
        "A recipe's benchmarks",
        "Every benchmark of one recipe, or only the newest",
        "GET",
        _either(
            "latest",
            "/benchmarks/recipe/{recipe_id:path}/latest",
            "/benchmarks/recipe/{recipe_id:path}",
        ),
        properties={"recipe_id": RECIPE_ID, "latest": _b("Only the newest")},
        required=("recipe_id",),
        body=None,
        read_only=True,
        routes=(
            "GET /api/benchmarks/recipe/{recipe_id}",
            "GET /api/benchmarks/recipe/{recipe_id}/latest",
        ),
    ),
    Tool(
        "run_benchmark",
        "Benchmark a run",
        "Benchmark a running run: a chat run with llama-benchy, a run that "
        "serves pictures or clips by timing them (seconds for one), a run "
        "that serves embeddings by timing batches of texts (texts a second), "
        "a speech run by timing spoken phrases (seconds of work a second of "
        "speech, and the first sound), a transcription run by transcribing a "
        "packaged recording (seconds a second of audio, word error rate), a "
        "music run by timing songs (seconds of work a second of track), a "
        "decision run by asking packaged typed questions (accuracy, Brier and "
        "ECE raw and after fitting temperatures, seconds a question and a "
        "batch). "
        "A kind with no driver is refused. "
        "Returns at once with "
        "status running; poll get_benchmark. Needs benchmarking turned on "
        "(get_config)",
        "POST",
        "/benchmarks",
        properties={
            "deployment_id": RUN_ID,
            "params": _o(
                "llama-benchy parameters for a chat run: pp, tg, depth, "
                "concurrency (lists of sizes and numbers of users) and runs; "
                "for pictures or clips: "
                "requests, size, steps, guidance_scale, warmup, prompt, timeout, "
                "and for clips seconds or num_frames with fps; for embeddings: "
                "requests, min_seconds, batch_size, words, warmup, timeout; for "
                "transcription: requests, min_seconds, language, api, warmup, "
                "timeout; for decisions: language, batch_size, latency_requests, "
                "min_seconds, warmup, timeout"
            ),
        },
        required=("deployment_id",),
    ),
    Tool(
        "compare_benchmarks",
        "Compare benchmarks",
        "Compare benchmark runs of one kind against a base: each figure at "
        "least two have, grouped, with every run's change from the base and "
        "whether it is better or worse (by the figure's direction), and what "
        "the runs asked for differently. Runs that measured different kinds "
        "(chat, image, video, embedding), or one that is still measuring, failed "
        "or measured nothing, are refused (409); a base that is not one of the "
        "ids is a 400",
        "POST",
        "/benchmarks/compare",
        properties={
            "run_ids": _strings("Benchmark ids to compare"),
            "base_id": _s("The one the others are set against; the first by default"),
        },
        required=("run_ids",),
        read_only=True,
    ),
    Tool(
        "delete_benchmark",
        "Delete a benchmark",
        "Remove a benchmark result",
        "DELETE",
        "/benchmarks/{id}",
        properties={"id": _s("Benchmark id")},
        required=("id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    # ── Models ───────────────────────────────────────────────────────────
    Tool(
        "list_models",
        "List models",
        "The models in the cache, with size and verification state",
        "GET",
        "/models",
        read_only=True,
    ),
    Tool(
        "get_model",
        "Get a model",
        "One cached model: revisions, files, size, verification",
        "GET",
        "/models/{model_id:path}",
        properties={"model_id": MODEL_ID},
        required=("model_id",),
        read_only=True,
    ),
    Tool(
        "get_model_presence",
        "Where a model is",
        "Ask each node whether it holds a verified copy of a model",
        "GET",
        "/models/{model_id:path}/presence",
        properties={
            "model_id": MODEL_ID,
            "nodes": TARGET_NODES,
            "revision": REVISION,
            "deep": _b("Hash every file, not only sizes"),
            "ssh_user": SSH_USER,
        },
        required=("model_id",),
        query=("nodes", "revision", "deep", "ssh_user"),
        read_only=True,
        timeout=300,
    ),
    Tool(
        "verify_model",
        "Verify a model",
        "Check the local copy of a model against its manifest",
        "GET",
        "/models/{model_id:path}/verify",
        properties={
            "model_id": MODEL_ID,
            "revision": REVISION,
            "deep": _b("Hash every file, not only sizes"),
            "use_cli": _b("Verify with the huggingface CLI"),
        },
        required=("model_id",),
        query=("revision", "deep", "use_cli"),
        read_only=True,
        timeout=600,
    ),
    Tool(
        "download_model",
        "Download a model",
        "Start downloading a model into the cache and return the job. The "
        "same request while one runs returns that job; a different one is "
        "refused naming it",
        "POST",
        "/models/download",
        properties={
            "model": MODEL_ID,
            "source": _s("Model source name (default: the first configured)"),
            "revision": REVISION,
            "allow_patterns": _strings(
                'Only files matching these globs, e.g. ["*Q4_K_M.gguf"]'
            ),
            "node": _s(
                "Download on this node, through its agent (default: models."
                "download_on decides: the control node, else the run's first "
                "node, else the node with the most free disk that reaches the Hub)"
            ),
        },
        required=("model",),
        open_world=True,
    ),
    Tool(
        "model_download_status",
        "Download status",
        "One download job by id, or every job when job_id is omitted",
        "GET",
        _either("job_id", "/models/downloads/{job_id}", "/models/downloads"),
        properties={"job_id": _s("Download job id")},
        read_only=True,
        routes=("GET /api/models/downloads", "GET /api/models/downloads/{job_id}"),
    ),
    Tool(
        "cancel_model_download",
        "Cancel a download",
        "Stop a model download between files",
        "POST",
        "/models/downloads/{job_id}/cancel",
        properties={"job_id": _s("Download job id")},
        required=("job_id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "sync_model",
        "Copy a model to nodes",
        "Replicate a verified model to nodes over the fabric where there is "
        "one, verified on each before it counts",
        "POST",
        "/models/{model_id:path}/sync",
        properties={
            "model_id": MODEL_ID,
            "nodes": TARGET_NODES,
            "revision": REVISION,
            "deep": _b("Hash every file on the node as well"),
            "force": _b("Transfer even to a node that holds a verified copy"),
            "ssh_user": SSH_USER,
        },
        required=("model_id", "nodes"),
        idempotent=True,
        timeout=600,
    ),
    Tool(
        "delete_model",
        "Delete a model",
        "Remove a model from the cache here and on the nodes named. Refused "
        "while a run uses it",
        "DELETE",
        "/models/{model_id:path}",
        properties={
            "model_id": MODEL_ID,
            "nodes": TARGET_NODES,
            "revision": _s("One revision; the whole repository when omitted"),
        },
        required=("model_id",),
        query=("nodes", "revision"),
        body=None,
        destructive=True,
        idempotent=True,
        timeout=300,
    ),
    Tool(
        "list_model_sources",
        "List model sources",
        "Where models are downloaded from",
        "GET",
        "/models/sources",
        read_only=True,
    ),
    Tool(
        "set_model_sources",
        "Change model sources",
        "Replace the model source list",
        "PUT",
        "/models/sources",
        properties={
            "sources": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Sources, as list_model_sources reports them",
            }
        },
        required=("sources",),
        idempotent=True,
    ),
    # ── Images ───────────────────────────────────────────────────────────
    Tool(
        "list_images",
        "List images",
        "The engine image catalogue: which images are present, size, engine, "
        "and whether a newer digest exists",
        "GET",
        "/images",
        read_only=True,
    ),
    Tool(
        "pull_image",
        "Pull an image",
        "Start pulling an engine image and return the job",
        "POST",
        "/images/pull",
        properties={"ref": IMAGE_REF},
        required=("ref",),
        open_world=True,
    ),
    Tool(
        "image_pull_status",
        "Pull status",
        "One image pull job by id, or every job when job_id is omitted",
        "GET",
        _either("job_id", "/images/pulls/{job_id}", "/images/pulls"),
        properties={"job_id": _s("Pull job id")},
        read_only=True,
        routes=("GET /api/images/pulls", "GET /api/images/pulls/{job_id}"),
    ),
    Tool(
        "cancel_image_pull",
        "Cancel a pull",
        "Stop an image pull",
        "POST",
        "/images/pulls/{job_id}/cancel",
        properties={"job_id": _s("Pull job id")},
        required=("job_id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "get_image_presence",
        "Where an image is",
        "Ask each node whether it holds an image, and at which digest",
        "GET",
        "/images/presence",
        properties={"ref": IMAGE_REF, "nodes": TARGET_NODES, "ssh_user": SSH_USER},
        required=("ref",),
        query=("ref", "nodes", "ssh_user"),
        read_only=True,
        timeout=120,
    ),
    Tool(
        "sync_image",
        "Copy an image to nodes",
        "Make nodes hold an image, pulled through the control node's registry",
        "POST",
        "/images/sync",
        properties={
            "ref": IMAGE_REF,
            "nodes": TARGET_NODES,
            "digest": _s("Pin a digest, sha256:…"),
            "ssh_user": SSH_USER,
        },
        required=("ref", "nodes"),
        idempotent=True,
        timeout=900,
    ),
    Tool(
        "delete_image",
        "Delete an image",
        "Remove an image here, and on the nodes named. Refused while a run uses it",
        "DELETE",
        "/images",
        properties={"ref": IMAGE_REF, "nodes": TARGET_NODES},
        required=("ref",),
        query=("ref", "nodes"),
        body=None,
        destructive=True,
        idempotent=True,
        timeout=300,
    ),
    Tool(
        "get_image_registry",
        "Image registry status",
        "The control node's image registry: running, address, what it holds",
        "GET",
        "/images/registry",
        read_only=True,
    ),
    Tool(
        "start_image_registry",
        "Start the image registry",
        "Start the control node's image registry",
        "POST",
        "/images/registry/start",
        body=None,
        idempotent=True,
        timeout=120,
    ),
    Tool(
        "stop_image_registry",
        "Stop the image registry",
        "Stop the control node's image registry (its blobs stay on disk)",
        "POST",
        "/images/registry/stop",
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "seed_image_registry",
        "Seed the image registry",
        "Copy an image into the control node's registry, digest preserved",
        "POST",
        "/images/registry/seed",
        properties={"ref": IMAGE_REF, "digest": _s("Expected digest, sha256:…")},
        required=("ref",),
        idempotent=True,
        open_world=True,
        timeout=900,
    ),
    # ── Nodes ────────────────────────────────────────────────────────────
    Tool(
        "list_nodes",
        "List nodes",
        "Every node: address, role, state, agent connection and currency, "
        "platform, fabric",
        "GET",
        "/nodes",
        read_only=True,
    ),
    Tool(
        "get_node",
        "Get a node",
        "One node by id",
        "GET",
        "/nodes/{node_id}",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        read_only=True,
    ),
    Tool(
        "discover_nodes",
        "Find nodes on the network",
        "Look for Spark Pulse peers announcing themselves over mDNS",
        "GET",
        "/nodes/discover",
        properties={"timeout": _n("Seconds to listen (0.1–15, default 3)")},
        query=("timeout",),
        read_only=True,
    ),
    Tool(
        "get_node_diagnostics",
        "Agent transport diagnostics",
        "The agent transport's state: which agents are connected and why "
        "the others are not",
        "GET",
        "/nodes/diagnostics",
        read_only=True,
    ),
    Tool(
        "add_node",
        "Register a node",
        "Register a machine as a node. Install its agent next with "
        "get_node_host_key and install_node_agent",
        "POST",
        "/nodes",
        properties={
            "name": _s("Display name"),
            "address": _s("Address the control plane reaches it at"),
            "ssh_user": _s("SSH user"),
            "ethernet_interface": _s("Ethernet interface to pin"),
            "infiniband_interfaces": _strings("RoCE interfaces to pin"),
            "fabric_mode": _s("Fabric mode: direct, dual or mesh"),
        },
        required=("name", "address"),
    ),
    Tool(
        "update_node",
        "Change a node",
        "Change a node's editable fields (name, address, ssh_user, interfaces, "
        "schedulable: false keeps new runs off it, existing runs are untouched; "
        "refused when it would leave no schedulable node)",
        "PATCH",
        "/nodes/{node_id}",
        properties={"node_id": NODE_ID, "changes": _o("Fields to change")},
        required=("node_id", "changes"),
        body="changes",
        idempotent=True,
    ),
    Tool(
        "remove_node",
        "Forget a node",
        "Drop a node from the registry. Its agent and its files are left alone",
        "DELETE",
        "/nodes/{node_id}",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        body=None,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "get_node_host_key",
        "Read a node's host key",
        "The node's SSH host key fingerprint. Show it to the operator and "
        "have them confirm it before install_node_agent",
        "GET",
        "/nodes/{node_id}/host-key",
        properties={"node_id": NODE_ID, "port": _i("SSH port (default 22)")},
        required=("node_id",),
        query=("port",),
        read_only=True,
    ),
    Tool(
        "install_node_agent",
        "Install a node's agent",
        "Install, enrol and start the agent on a registered node over SSH. "
        "auth control_plane_key needs no secret; password and key pass their "
        "secret through this conversation",
        "POST",
        "/nodes/{node_id}/install",
        properties={
            "node_id": NODE_ID,
            "username": _s("SSH user"),
            "auth": _s("How to log in", enum=["control_plane_key", "password", "key"]),
            "host_key_fingerprint": _s(
                "The fingerprint get_node_host_key returned, confirmed by the operator"
            ),
            "password": _s("SSH password, for auth password"),
            "private_key": _s("Private key text, for auth key"),
            "passphrase": _s("The private key's passphrase"),
            "sudo_password": _s("sudo password, for a node that asks for one"),
            "port": _i("SSH port (default 22)"),
            "scope": _s("Install scope", enum=["auto", "user"]),
            "control_host": _s("Address the node should dial the control plane at"),
            "force_helper": {
                "type": "boolean",
                "description": "Reinstall the privileged helper even over a newer one, with no checks of the old one (recovery after a suspected compromise)",
            },
        },
        required=("node_id", "username", "auth", "host_key_fingerprint"),
        timeout=600,
    ),
    Tool(
        "update_node_agent",
        "Update a node's agent",
        "Push the shipped agent to a peer over its agent stream",
        "POST",
        "/nodes/{node_id}/update",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        body=None,
        idempotent=True,
        timeout=300,
    ),
    Tool(
        "get_node_signals",
        "Get a node's memory pressure",
        "Memory pressure (PSI) and reclaim, compaction, OOM and swap rates for "
        "a node, sampled every 5 seconds from its agent. " + POINTS,
        "GET",
        "/nodes/{node_id}/signals",
        properties={
            "node_id": NODE_ID,
            "window": HISTORY_WINDOW,
            "since": {
                "type": "number",
                "description": "Unix seconds; return only readings newer than this",
            },
        },
        required=("node_id",),
        query=("window", "since"),
        read_only=True,
    ),
    Tool(
        "get_node_health",
        "Get what the health sweep found on a node",
        "The doctor's light checks as the background sweep last read them "
        "through the node's agent: findings (check, status, detail, remedy), "
        "when the node last answered, and `stale` with a reason when it could "
        "not be asked at the last sweep (the findings are then its previous "
        "ones, never a clean bill). Read-only; the repair is the node's doctor",
        "GET",
        "/nodes/{node_id}/health",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        read_only=True,
    ),
    Tool(
        "get_node_doctor_history",
        "Get what the doctor found and did on a node",
        "The doctor's kept history for a node, newest first: reads that found "
        "something or whose statuses changed (`diagnose`), each `treat`, one "
        "`repair` row per step (`via` helper, ssh or human, and whether it "
        "`applied`) and the sweep's `transition`s, with who ran it and how it "
        "was triggered. Bounded per node and by age; the limits are in the "
        "answer. Read-only",
        "GET",
        "/nodes/{node_id}/doctor/history",
        properties={
            "node_id": NODE_ID,
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
                "description": "Rows to return (default 100)",
            },
            "before_seq": {
                "type": "integer",
                "minimum": 1,
                "description": "Only rows with a smaller `seq` (the previous "
                "page's `next_before_seq`)",
            },
        },
        required=("node_id",),
        query=("limit", "before_seq"),
        read_only=True,
    ),
    Tool(
        "get_node_events",
        "Get what a node's host reported",
        "The durable timeline of what a node's host reported, newest first: "
        "GPU Xid errors, OOM kills, reclaim stalls, RDMA registration "
        "failures, each with the process and container where there is one. "
        "A gap row says events were missed. `reachable: false` means the "
        "node could not be asked, not that nothing happened",
        "GET",
        "/nodes/{node_id}/events",
        properties={
            "node_id": NODE_ID,
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 1000,
                "description": "Events to return (default 200)",
            },
            "before_id": {
                "type": "integer",
                "minimum": 1,
                "description": "Page cursor: `next_before_id` of the previous page",
            },
            "kind": {
                "type": "string",
                "description": "Only this kind, e.g. gpu.xid or mem.oom_kill",
            },
            "q": {
                "type": "string",
                "maxLength": 200,
                "description": "Only events holding every one of these words: in "
                "the kind, process, pid, container, run, detail or UTC time",
            },
        },
        required=("node_id",),
        query=("limit", "before_id", "kind", "q"),
        read_only=True,
    ),
    Tool(
        "get_node_helper",
        "Read a node's privileged helper",
        "The state of a node's two helper services, serve and actions, each "
        "running, stopped, absent, incompatible, refused or unknown (an agent "
        "too old to ask, or a node that could not be asked), with version, "
        "capabilities and what each cannot offer here",
        "GET",
        "/nodes/{node_id}/helper",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        read_only=True,
    ),
    Tool(
        "set_gpu_wired_limit",
        "Set a Mac's GPU memory limit",
        "How much of a Mac's memory its GPU may keep, in MB; 0 lets macOS "
        "choose. The node's helper sets it, refuses a figure outside its bounds "
        "and applies it again after a reboot",
        "POST",
        "/nodes/{node_id}/gpu-wired-limit",
        properties={"node_id": NODE_ID, "limit_mb": _i("The limit in MB, or 0")},
        required=("node_id", "limit_mb"),
    ),
    Tool(
        "get_gpu_clock_limit",
        "Read a node's GPU clock limit",
        "The graphics clock limit this app set on a node (0 for none), the "
        "GPU's own maximum, whether it is kept across a reboot (persisted) and "
        "whether it has been applied since the node last started (active). A limit set "
        "by hand cannot be seen: the driver reports no locked clock. Says why "
        "when the node's helper cannot be asked",
        "GET",
        "/nodes/{node_id}/gpu-clock-limit",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        read_only=True,
    ),
    Tool(
        "set_gpu_clock_limit",
        "Limit a GB10's GPU clock",
        "Keep a GB10's graphics clock at or below a limit in MHz (1400 up to the "
        "GPU's maximum; 2200 is the suggested value), or 0 to take away any "
        "limit and reset the clocks. Kept across a reboot. Another user measured "
        "less heat and power for about 1% speed; nothing here has measured it "
        "on this node",
        "POST",
        "/nodes/{node_id}/gpu-clock-limit",
        properties={"node_id": NODE_ID, "max_mhz": _i("The limit in MHz, or 0")},
        required=("node_id", "max_mhz"),
        idempotent=True,
    ),
    Tool(
        "tidy_node_memory",
        "Tidy a node's memory",
        "Drop the page cache and compact free memory on one node, so an "
        "engine can get a block of memory the GPU driver can use. Takes about "
        "two seconds through the helper. Answers what was done and by which "
        "path, the memory before and after, and the runs on the node: builds "
        "and model loads there read from disk again for a while, and a "
        "serving engine may pause briefly (not measured under load). "
        "`status` is `tidied`, `failed` or `not_confirmed` (the write may "
        "have happened). Not offered for a Mac",
        "POST",
        "/nodes/{node_id}/memory/tidy",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        body=None,
        timeout=60,
    ),
    Tool(
        "list_trial_runs",
        "List the runs a setting can be measured on",
        "The chat runs serving on a node, which a before-and-after measurement "
        "can use, and how many minutes it takes",
        "GET",
        "/trials/runs",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        query=("node_id",),
        body=None,
        read_only=True,
    ),
    Tool(
        "list_setting_trials",
        "List before-and-after measurements",
        "Measurements of a node setting, newest first, of one node when "
        "node_id is given",
        "GET",
        "/trials",
        properties={"node_id": _s("Only this node's, as list_nodes reports it")},
        query=("node_id",),
        body=None,
        read_only=True,
    ),
    Tool(
        "get_setting_trial",
        "Read one before-and-after measurement",
        "Its legs, which are benchmarks (compare them on the compare page), the "
        "verdict in speed, temperature and power (or that none is measurable), "
        "and whether the setting was put back",
        "GET",
        "/trials/{trial_id}",
        properties={"trial_id": _s("Trial id")},
        required=("trial_id",),
        body=None,
        read_only=True,
    ),
    Tool(
        "start_setting_trial",
        "Measure a node setting before and after",
        "Benchmark a run that is ALREADY serving nine times (a thrown-away warm-up, then A B B A B A A B) while the GPU clock "
        "limit alternates on EVERY node of the run, then say whether decode speed "
        "was faster, slower or not measurably different, with temperature and "
        "power beside it. Starts "
        "no run. The run's real users will notice for the minutes list_trial_runs "
        "gives. The setting is put back (where a node still holds what the "
        "measurement set) if it is cancelled, fails, or the control plane "
        "restarts; when it completes it stays at the tried value until "
        "undo_setting_trial or keep_setting_trial",
        "POST",
        "/trials",
        properties={
            "node_id": NODE_ID,
            "deployment_id": _s(
                "The serving run to measure, as list_trial_runs gives it"
            ),
            "value": _i("The GPU clock limit to try, in MHz"),
        },
        required=("node_id", "deployment_id", "value"),
    ),
    Tool(
        "cancel_setting_trial",
        "Cancel a before-and-after measurement",
        "Stop it now and put the setting back as it was",
        "POST",
        "/trials/{trial_id}/cancel",
        properties={"trial_id": _s("Trial id")},
        required=("trial_id",),
        body=None,
        idempotent=True,
    ),
    Tool(
        "stop_restoring_setting_trial",
        "Stop putting a measured setting back",
        "Give up putting a setting back after a measurement that could not "
        "reach a node: the debt is dropped with a note naming what the node may "
        "still hold, and the node is free for another measurement",
        "POST",
        "/trials/{trial_id}/stop-restoring",
        properties={"trial_id": _s("Trial id")},
        required=("trial_id",),
        body=None,
    ),
    Tool(
        "apply_setting_trial_anyway",
        "Apply a setting a measurement could not judge",
        "After a measurement that ended without an answer (too much other "
        "traffic, or a figure missing) and put every node back: set the tried "
        "value on every node of the run anyway, on the person's say-so",
        "POST",
        "/trials/{trial_id}/apply",
        properties={"trial_id": _s("Trial id")},
        required=("trial_id",),
        body=None,
    ),
    Tool(
        "keep_setting_trial",
        "Keep a measured setting",
        "After a completed measurement: record that the tried value stays",
        "POST",
        "/trials/{trial_id}/keep",
        properties={"trial_id": _s("Trial id")},
        required=("trial_id",),
        body=None,
        idempotent=True,
    ),
    Tool(
        "undo_setting_trial",
        "Put a measured setting back",
        "After a completed measurement: put the setting back as it was before "
        "the trial (keeping the tried value needs no call)",
        "POST",
        "/trials/{trial_id}/undo",
        properties={"trial_id": _s("Trial id")},
        required=("trial_id",),
        body=None,
        idempotent=True,
    ),
    Tool(
        "probe_node_outbound",
        "Check a node's internet",
        "Check now whether a node reaches the Hugging Face Hub and the image "
        "registries (one HEAD and one GET /v2/ each, no credential). Answers "
        "reachable, unreachable or unknown per target",
        "POST",
        "/nodes/{node_id}/outbound-probe",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        body=None,
        idempotent=True,
        timeout=60,
    ),
    Tool(
        "diagnose_node",
        "Diagnose a node",
        "Run the doctor on a node (read-only): docker, GPU runtime, sudoers, "
        "cache ownership, memory tuning. Logs into the node",
        "GET",
        "/nodes/{node_id}/doctor",
        properties={"node_id": NODE_ID},
        required=("node_id",),
        read_only=True,
        timeout=300,
    ),
    Tool(
        "treat_node",
        "Repair a node",
        "Repair the doctor's fixable-here findings and check again, each by the "
        "way the node allows: its privileged helper, SSH with sudo, or the line "
        "to run on that machine (repairs[].via says which). Works on the control "
        "node too. A disruptive helper repair runs only while sign-in is on. "
        "Tunings change only when named in apply or restore; the privileged "
        'helper is installed only when apply names "helper"; the kho-off fix of '
        "a known kernel problem is written by naming it in apply and removed "
        "by naming it in restore (it needs a reboot, which is never done here)",
        "POST",
        "/nodes/{node_id}/doctor",
        properties={
            "node_id": NODE_ID,
            "sudo_password": _s(
                "sudo password, used for this call only and only for an SSH "
                "fallback step that needs root"
            ),
            "apply": _strings(
                'Node tuning ids to apply, "helper" to install the privileged '
                'helper, or "kho-off" to write that kernel command-line setting'
            ),
            "restore": _strings(
                'Node tuning ids to restore, or "kho-off" to remove it'
            ),
            "force": _strings(
                "Check ids (for example docker-socket) whose Docker restart is "
                "made over whatever it is still running, after that repair "
                "answered needs-a-decision"
            ),
        },
        required=("node_id",),
        destructive=True,
        timeout=600,
    ),
    Tool(
        "get_fabric",
        "Read the fabric",
        "Each node's ConnectX ports and addresses, and the plan that would "
        "address them",
        "GET",
        "/fabric",
        properties={"override": _b("Plan to re-address already-valid nodes too")},
        query=("override",),
        read_only=True,
    ),
    Tool(
        "apply_fabric",
        "Configure the fabric",
        "Apply the fabric plan through each node's agent (nmcli), then read "
        "the ports back and ping the peers",
        "POST",
        "/fabric/apply",
        properties={
            "node_ids": _strings("Only these nodes; every proposed node when empty"),
            "override": _b("Re-address already-valid nodes too"),
        },
        destructive=True,
        timeout=300,
    ),
    Tool(
        "run_discovery",
        "Probe this machine's network",
        "Discover this machine's interfaces and fabric",
        "POST",
        "/discovery",
        body=None,
        read_only=True,
        timeout=120,
    ),
    Tool(
        "get_discovery_validation",
        "Validate the network",
        "Check the discovered network against what a cluster needs",
        "GET",
        "/discovery/validation",
        read_only=True,
    ),
    # ── Memory and caches ────────────────────────────────────────────────
    Tool(
        "get_memory",
        "Node memory and GPU",
        "Every node's GPU, memory, disk and GPU processes, each asked "
        "through its own agent. Per GPU: utilisation, temperature, power, and "
        "where the NVML sensor reads them clocks against their maxima (MHz), "
        "performance state, throttle_reasons (null: not measured; [] none "
        "active; idle is not a fault) with throttle_faults, ECC, energy, PCIe "
        "and driver versions. A field the device does not report is null, "
        "never zero. gpu_source per node says which reader answered: nvml, "
        "nvidia-smi, iokit (a Mac) or none. A Mac also reports mac_pressure "
        "(level normal, warning or critical), thermal_state (nominal, fair, "
        "serious or critical) in place of a temperature, the GPU's working_set in MiB, "
        "and gpu_percent per process instead of memory",
        "GET",
        "/memory",
        read_only=True,
    ),
    Tool(
        "get_usage_history",
        "Get GPU and memory use over the last hours or days",
        "GPU utilization, temperature, power, memory in use and the traffic of "
        "each RoCE port (Gbit/s, RDMA included) for every node (or one), sampled every 10 seconds from its agent. A figure a device "
        "does not report is null. A node that stopped answering keeps its "
        "readings and says why. " + POINTS,
        "GET",
        "/memory/history",
        properties={
            "node_id": _s("Only this node"),
            "window": HISTORY_WINDOW,
            "since": {
                "type": "number",
                "description": "Unix seconds; return only readings newer than this",
            },
        },
        query=("node_id", "window", "since"),
        read_only=True,
    ),
    Tool(
        "kill_gpu_process",
        "End a GPU process",
        "End a GPU process on a node. A process of one of our runs is ended "
        "by stopping its container",
        "DELETE",
        "/memory/processes/{pid}",
        properties={
            "pid": _i("Process id, as get_memory reports it"),
            "node": _s("Address of the node the process is on"),
            "force": _b("SIGKILL rather than SIGTERM"),
        },
        required=("pid", "node"),
        query=("node", "force"),
        body=None,
        destructive=True,
    ),
    Tool(
        "list_cache",
        "List engine caches",
        "Every node's engine caches and their sizes",
        "GET",
        "/cache",
        read_only=True,
        timeout=120,
    ),
    Tool(
        "clean_cache",
        "Empty a cache",
        "Empty one engine cache on one node",
        "POST",
        "/cache/clean",
        properties={
            "node": _s("Node id, as list_cache reports it"),
            "name": _s("Cache name, as list_cache reports it"),
        },
        required=("node", "name"),
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "clean_all_caches",
        "Empty a node's caches",
        "Empty every engine cache on one node, except the model cache",
        "POST",
        "/cache/clean-all",
        properties={"node": _s("Node id, as list_cache reports it")},
        required=("node",),
        destructive=True,
        idempotent=True,
    ),
]

TOOLS_BY_NAME: dict[str, Tool] = {tool.name: tool for tool in TOOLS}

_OWN_ASSISTANT = (
    "a person's conversations with the app's own assistant and what it keeps in "
    "mind for them; an MCP client keeps its own"
)

#: REST routes with no tool, and why. The coverage test fails on a route that
#: is in neither place.
EXCLUDED_ROUTES: dict[str, str] = {
    "POST /api/update/upgrade": (
        "installing a release and restarting the control plane is the "
        "operator's decision, made in the console or with `spark-pulse "
        "upgrade`; a tool call would end the session that made it"
    ),
    "POST /api/deployments/placement": (
        "the picker's line for where a run with no node would go; "
        "plan_deployment carries the same `placement` to a tool"
    ),
    "GET /api/assistant": (
        "which running model answers in the app's own assistant; an MCP client "
        "brings its own model"
    ),
    "POST /api/assistant/turn": (
        "the app's assistant calls these same tools; a tool for it would be a "
        "model asking a model"
    ),
    "GET /api/assistant/conversations": _OWN_ASSISTANT,
    "DELETE /api/assistant/conversations": _OWN_ASSISTANT,
    "GET /api/assistant/conversations/{conversation_id}": _OWN_ASSISTANT,
    "DELETE /api/assistant/conversations/{conversation_id}": _OWN_ASSISTANT,
    "GET /api/assistant/memory": _OWN_ASSISTANT,
    "DELETE /api/assistant/memory": _OWN_ASSISTANT,
    "DELETE /api/assistant/memory/{memory_id}": _OWN_ASSISTANT,
    "GET /api/playground/runs": (
        "the picker's list of ready runs for the page; list_deployments says "
        "the same to a tool, with every run"
    ),
    "POST /api/playground/{run_id}/chat": (
        "a streamed conversation for a person at the page; a tool has "
        "check_model to know the run answers"
    ),
    "POST /api/playground/{run_id}/embeddings": (
        "an interactive panel of the page; check_model covers whether the run works"
    ),
    "POST /api/playground/{run_id}/decision": (
        "an interactive panel of the page; check_model covers whether the run works"
    ),
    "POST /api/playground/{run_id}/image": (
        "an interactive panel of the page that returns a picture; "
        "check_model covers whether the run works"
    ),
    "GET /api/playground/{run_id}/voices": (
        "the speech panel's voice list; it has no use apart from the page"
    ),
    "POST /api/playground/{run_id}/speech": (
        "an interactive panel of the page that returns audio; "
        "check_model covers whether the run works"
    ),
    "POST /api/playground/{run_id}/transcription": (
        "an interactive panel of the page that takes an uploaded recording; "
        "check_model covers whether the run works"
    ),
    "POST /api/nodes/join-tokens": (
        "a join token is a credential that lets a machine enrol; it is minted "
        "by the operator, in the browser or `spark-pulse node join-token`, "
        "never by a tool call"
    ),
    "DELETE /api/nodes/join-tokens/{token_id}": (
        "revoking a join token is the operator's half of minting one; the "
        "credential is never in a tool's reach, so neither is ending it"
    ),
    "POST /api/nodes/{node_id}/admit": (
        "admitting a node that joined with a token is the human approval the "
        "token flow exists to require; a client must not approve its own join"
    ),
    "POST /api/nodes/{node_id}/deny": (
        "the other half of the operator's approval decision, kept with admit"
    ),
    "POST /api/nodes/{node_id}/helper/install": (
        "it takes a login and a sudo password to put a root service on a "
        "node: the operator's to type in the browser. treat_node "
        "installs the helper where no secret is needed"
    ),
    "GET /api/mcp/tools": (
        "the Settings page's copy of this catalogue; a client reads it with "
        "tools/list"
    ),
    "GET /api/oauth/grants": (
        "the credentials MCP clients hold are the operator's to manage, from "
        "Settings → Access, not something a client lists about the others"
    ),
    "DELETE /api/oauth/grants/{client_id:path}": (
        "disconnecting an MCP client is the operator's decision, made in the "
        "browser; a tool for it would let one client cut off another"
    ),
    "POST /api/custom-files/recipes/upload": (
        "a multipart file upload; save_custom_recipe takes the YAML itself"
    ),
    "POST /api/custom-files/mods/upload": (
        "a multipart upload; save_custom_mod takes the files themselves"
    ),
    "POST /api/oci/background/start": (
        "the updater's process lifecycle; set_oci_auto_update governs it"
    ),
    "POST /api/oci/background/stop": (
        "the updater's process lifecycle; set_oci_auto_update governs it"
    ),
}


# ── Argument validation ──────────────────────────────────────────────────────

_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def _type_ok(value: Any, kind: str) -> bool:
    if kind in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[kind])


def validate_arguments(tool: Tool, args: Any) -> str | None:
    """What is wrong with ``args`` for ``tool``, or ``None`` when nothing is.

    Only what the catalogue's schemas use: an object of known properties,
    the required ones present, each of its declared type (array items too)
    and inside its enum. The REST endpoint validates the rest, and its
    refusal comes back as the tool's error.
    """
    if not isinstance(args, dict):
        return "arguments must be an object"
    unknown = sorted(set(args) - set(tool.properties))
    if unknown:
        return (
            f"unknown argument(s): {', '.join(unknown)}; "
            f"{tool.name} takes {', '.join(sorted(tool.properties)) or 'none'}"
        )
    missing = [name for name in tool.required if args.get(name) is None]
    if missing:
        return f"missing required argument(s): {', '.join(missing)}"
    for name, value in list(args.items()):
        if value is None:
            continue
        schema = tool.properties[name]
        kind = schema.get("type")
        # 1234.0 is what some clients send for 1234; forwarded as-is it would
        # land in a path or a query as "1234.0" and fail to parse there.
        if kind == "integer" and isinstance(value, float) and value.is_integer():
            value = args[name] = int(value)
        if kind and not _type_ok(value, kind):
            return f"{name} must be {'an' if kind[0] in 'aeiou' else 'a'} {kind}"
        if "enum" in schema and value not in schema["enum"]:
            return f"{name} must be one of {', '.join(map(str, schema['enum']))}"
        item_kind = schema.get("items", {}).get("type")
        if kind == "array" and item_kind:
            if not all(_type_ok(item, item_kind) for item in value):
                return f"every item of {name} must be {item_kind}"
    try:
        tool.request(args)
    except UnsafePathArgument as exc:
        return str(exc)
    return None
