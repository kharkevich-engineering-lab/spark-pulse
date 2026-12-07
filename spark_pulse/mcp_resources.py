"""MCP resources: the cluster's state, addressable by URI.

Every resource is a read-only tool under another name. ``spark-pulse://runs``
is ``list_deployments``, ``spark-pulse://runs/{id}/logs`` is
``get_deployment_logs`` with that id — so a resource reads exactly what the
tool returns, through the same in-process REST call, and there is no second
way of fetching anything to keep in step with the first.

Static resources are the collections; templates are the per-item ones, and
their variables are offered through ``completion/complete`` from the matching
list. A resource can also be watched: ``subscriptions/listen`` with
``resourceSubscriptions`` re-reads it and says when it changed
(``mcp_listen``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote, unquote

SCHEME = "spark-pulse://"


@dataclass(frozen=True)
class Resource:
    """One resource or resource template, and the tool that reads it."""

    uri: str  # a URI, or a template with {variables}
    name: str
    title: str
    description: str
    tool: str
    #: Template variable → the tool argument it fills.
    args: dict[str, str] = field(default_factory=dict)
    #: Fixed tool arguments.
    fixed: dict[str, Any] = field(default_factory=dict)
    #: How long a client may treat a read as fresh. Live state is stale at once.
    ttl_ms: int = 0

    @property
    def is_template(self) -> bool:
        return "{" in self.uri

    def variables(self) -> list[str]:
        return re.findall(r"\{(\w+)\}", self.uri)

    def match(self, uri: str) -> dict[str, str] | None:
        """The variables ``uri`` fills in this template, or None."""
        if not self.is_template:
            return {} if uri == self.uri else None
        pattern = "^" + re.sub(r"\\\{(\w+)\\\}", r"(?P<\1>[^/]+)", re.escape(self.uri))
        found = re.match(pattern + "$", uri)
        if found is None:
            return None
        return {k: unquote(v) for k, v in found.groupdict().items()}

    def tool_arguments(self, variables: dict[str, str]) -> dict[str, Any]:
        args = dict(self.fixed)
        for var, value in variables.items():
            args[self.args.get(var, var)] = value
        return args

    def definition(self) -> dict[str, Any]:
        key = "uriTemplate" if self.is_template else "uri"
        return {
            key: self.uri,
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "mimeType": "application/json",
        }


def _r(uri: str, name: str, title: str, description: str, tool: str, **kw) -> Resource:
    return Resource(SCHEME + uri, name, title, description, tool, **kw)


RESOURCES: list[Resource] = [
    _r("runs", "runs", "Runs", "Every run, live and finished.", "list_deployments"),
    _r("nodes", "nodes", "Nodes", "The nodes and their agents.", "list_nodes"),
    _r(
        "memory",
        "memory",
        "Memory",
        "GPU, memory and disk on every node, and the GPU processes.",
        "get_memory",
    ),
    _r(
        "recipes",
        "recipes",
        "Recipes",
        "Every recipe, with whether it fits this fleet.",
        "list_recipes",
        ttl_ms=60_000,
    ),
    _r("models", "models", "Models", "Downloaded models.", "list_models"),
    _r("images", "images", "Images", "Engine images on this node.", "list_images"),
    _r(
        "engines",
        "engines",
        "Engines",
        "The engine registry.",
        "list_engines",
        ttl_ms=60_000,
    ),
    _r(
        "benchmarks",
        "benchmarks",
        "Benchmarks",
        "Benchmark results.",
        "list_benchmarks",
    ),
    _r("settings", "settings", "Settings", "Settings, secrets masked.", "get_settings"),
    _r(
        "scheduled-deploys",
        "scheduled-deploys",
        "Scheduled runs",
        "Runs waiting for their model to download.",
        "list_scheduled_deploys",
    ),
]

TEMPLATES: list[Resource] = [
    _r(
        "runs/{id}",
        "run",
        "Run",
        "One run: phase, nodes, ports, error.",
        "get_deployment",
    ),
    _r(
        "runs/{id}/logs",
        "run-logs",
        "Run logs",
        "The last lines of a run's logs.",
        "get_deployment_logs",
    ),
    _r(
        "runs/{id}/events",
        "run-events",
        "Run events",
        "A run's stored event timeline, newest first.",
        "get_deployment_events",
    ),
    _r(
        "runs/{id}/metrics",
        "run-metrics",
        "Run metrics",
        "The last hour of a run's engine metrics.",
        "get_deployment_metrics",
    ),
    _r(
        "nodes/{node_id}",
        "node",
        "Node",
        "One node and its agent.",
        "get_node",
    ),
    _r(
        "recipes/{recipe_id}",
        "recipe",
        "Recipe",
        "One recipe.",
        "get_recipe",
        ttl_ms=60_000,
    ),
    _r(
        "models/{model_id}",
        "model",
        "Model",
        "One downloaded model.",
        "get_model",
    ),
    _r(
        "benchmarks/{id}",
        "benchmark",
        "Benchmark",
        "One benchmark result.",
        "get_benchmark",
    ),
]

ALL: list[Resource] = RESOURCES + TEMPLATES


def resolve(uri: str) -> tuple[Resource, dict[str, str]] | None:
    """The resource a URI names and its variables, or None."""
    if not isinstance(uri, str) or not uri.startswith(SCHEME):
        return None
    for resource in ALL:
        variables = resource.match(uri)
        if variables is not None:
            return resource, variables
    return None


def uri_for(template: str, **variables: str) -> str:
    uri = template
    for key, value in variables.items():
        uri = uri.replace("{" + key + "}", quote(value, safe=""))
    return uri


# ── Completion ───────────────────────────────────────────────────────────────

#: What a variable (in a template or a prompt argument) is completed from:
#: a list tool, and how to take the ids out of its answer.
_ID_SOURCES: dict[str, tuple[str, Callable[[Any], list[str]]]] = {}


def _ids(key: str, field_name: str = "id") -> Callable[[Any], list[str]]:
    def take(data: Any) -> list[str]:
        items = data.get(key, []) if isinstance(data, dict) and key else data
        if not isinstance(items, list):
            return []
        return [
            str(item[field_name])
            for item in items
            if isinstance(item, dict) and item.get(field_name)
        ]

    return take


def _node_addresses(data: Any) -> list[str]:
    if not isinstance(data, list):
        return []
    return [str(n["address"]) for n in data if isinstance(n, dict) and n.get("address")]


_ID_SOURCES.update(
    {
        "id": ("list_deployments", _ids("")),
        "deployment_id": ("list_deployments", _ids("")),
        "run": ("list_deployments", _ids("")),
        "recipe_id": ("list_recipes", _ids("")),
        "recipe": ("list_recipes", _ids("")),
        "node_id": ("list_nodes", _ids("")),
        "nodes": ("list_nodes", _node_addresses),
        "model_id": ("list_models", _ids("models")),
        "model": ("list_models", _ids("models")),
    }
)

#: For a template variable named ``id``, which list it is depends on the
#: template: ``runs/{id}`` is a run, ``benchmarks/{id}`` a benchmark.
_TEMPLATE_ID_SOURCES: dict[str, tuple[str, Callable[[Any], list[str]]]] = {
    SCHEME + "benchmarks/{id}": ("list_benchmarks", _ids("", "benchmark_id")),
}

MAX_COMPLETIONS = 100


def completion_source(
    variable: str, template: str | None = None
) -> tuple[str, Callable[[Any], list[str]]] | None:
    """Which list tool completes ``variable``, and how to read ids from it."""
    if template and variable == "id" and template in _TEMPLATE_ID_SOURCES:
        return _TEMPLATE_ID_SOURCES[template]
    return _ID_SOURCES.get(variable)


def rank(values: list[str], typed: str) -> dict[str, Any]:
    """Values starting with what was typed first, then containing it; at most
    ``MAX_COMPLETIONS``, with the total and whether there are more."""
    typed_lower = (typed or "").lower()
    unique = list(dict.fromkeys(values))
    prefix = [v for v in unique if v.lower().startswith(typed_lower)]
    inner = [v for v in unique if typed_lower in v.lower() and v not in prefix]
    matches = sorted(prefix) + sorted(inner)
    return {
        "values": matches[:MAX_COMPLETIONS],
        "total": len(matches),
        "hasMore": len(matches) > MAX_COMPLETIONS,
    }


__all__ = [
    "ALL",
    "RESOURCES",
    "SCHEME",
    "TEMPLATES",
    "Resource",
    "completion_source",
    "rank",
    "resolve",
    "uri_for",
]
