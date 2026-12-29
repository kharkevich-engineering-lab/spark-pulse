#!/usr/bin/env python3
"""Write the reference tables that the code already knows.

The reference pages keep their prose by hand and take their tables from the
code, between markers::

    <!-- generated:cli-commands -->
    ... written by this script ...
    <!-- /generated:cli-commands -->

* ``cli-commands``  (docs/reference/cli.md): the click tree in ``spark_pulse/cli.py``.
* ``api-routes``    (docs/reference/api.md): the OpenAPI schema, by tag.
* ``mcp-tools``, ``mcp-excluded``, ``mcp-resources``, ``mcp-prompts``
  (docs/reference/mcp.md): ``mcp_tools.TOOLS``, ``mcp_tools.EXCLUDED_ROUTES``,
  ``mcp_resources`` and ``mcp_prompts``.
* ``config-settings``, ``config-other`` (docs/reference/configuration.md):
  ``config.yaml``, the Settings allowlists and ``spark_pulse/config_help.py``.
* ``helper-actions`` (docs/reference/helper.md): ``helper.proto``.

Usage::

    python scripts/generate-reference.py           # rewrite the pages
    python scripts/generate-reference.py --check   # exit 1 when a page is stale

A description the code lacks is written at its source (a docstring, a help
string, a comment in ``helper.proto``, ``config_help.py``), never in a page.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"


def _isolate() -> None:
    """Import the app as a fresh install in simulation would see it: no user
    settings, no environment overrides, so the output is the same everywhere."""
    for name in list(os.environ):
        if name.startswith(("SPARK_PULSE_", "OCI_")) or name in (
            "WEBUI_PORT",
            "HF_TOKEN",
            "HF_ENDPOINT",
        ):
            del os.environ[name]
    os.environ["HOME"] = tempfile.mkdtemp(prefix="reference-home-")
    os.environ["SIMULATION_MODE"] = "1"
    os.environ["COLUMNS"] = "200"
    sys.path.insert(0, str(ROOT))


def _cell(text: object) -> str:
    """One table cell: a pipe and a newline would end it."""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def _sentence(text: str) -> str:
    """The opening of a docstring or comment: whole sentences until it is long
    enough to say something, with issue numbers and RST double ticks gone."""
    text = " ".join(text.strip().split())
    text = re.sub(r"\s*\(#\d+(?:[, ]+#\d+)*\)", "", text)
    text = re.sub(r",? #\d+\b", "", text)
    text = text.replace("``", "`")
    parts = re.split(r"(?<=[a-z0-9`)\"])\.\s+(?=[A-Z`])", text)
    out = parts[0]
    for part in parts[1:]:
        if len(out) >= 50:
            break
        out += ". " + part
    if len(parts) > 1 and not out.endswith((".", "?", "!")):
        out += "."
    return out


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


# ── CLI ──────────────────────────────────────────────────────────────────────


def cli_commands() -> str:
    import click

    from spark_pulse.cli import main

    out: list[str] = []

    def walk(command: Any, path: list[str]) -> None:
        if command.hidden:
            return
        if path and not isinstance(command, click.Group):
            out.append(_command_section(command, path))
        if isinstance(command, click.Group):
            for name in sorted(command.commands):
                walk(command.commands[name], path + [name])

    def _command_section(command: Any, path: list[str]) -> str:
        context = click.Context(command, info_name=path[-1])
        usage = command.collect_usage_pieces(context)
        title = " ".join(["spark-pulse"] + path)
        lines = [f"### `{title}`", ""]
        help_text = " ".join((command.help or "").split())
        if help_text:
            lines += [_first_paragraph(command.help or ""), ""]
        lines += ["```", f"{title} {' '.join(usage)}".rstrip(), "```", ""]
        rows = []
        for param in command.params:
            if param.hidden if hasattr(param, "hidden") else False:
                continue
            if isinstance(param, click.Argument):
                rows.append(
                    [
                        f"`{param.human_readable_name.upper()}`",
                        "argument" + (", required" if param.required else ""),
                        "",
                        "",
                    ]
                )
                continue
            names = ", ".join(
                f"`{o}`" for o in list(param.opts) + list(param.secondary_opts)
            )
            kind = "flag" if getattr(param, "is_flag", False) else _type_name(param)
            default = _default(param)
            rows.append([names, kind, default, getattr(param, "help", "") or ""])
        if rows:
            lines.append(_table(["Option", "Type", "Default", "What it does"], rows))
            lines.append("")
        return "\n".join(lines)

    walk(main, [])
    return "\n".join(out).rstrip()


def _first_paragraph(text: str) -> str:
    return " ".join(text.strip().split("\n\n")[0].split())


def _type_name(param: Any) -> str:
    import click

    kind = param.type
    if isinstance(kind, click.Choice):
        return " or ".join(f"`{c}`" for c in kind.choices)
    name = getattr(kind, "name", "text")
    return {
        "text": "text",
        "integer": "integer",
        "float": "number",
        "path": "path",
    }.get(name, name)


def _default(param: Any) -> str:
    value = getattr(param, "default", None)
    if type(value).__name__ == "Sentinel" or callable(value):
        return ""
    if value is None or value is False or value == () or value == "":
        return ""
    if getattr(param, "is_flag", False) and value is True:
        return "on"
    return f"`{value}`"


# ── HTTP routes ──────────────────────────────────────────────────────────────

#: Route groups in the order a reader looks for them, with their headings.
_TAG_ORDER = [
    ("deployments", "Runs"),
    ("preflight", "Pre-flight"),
    ("playground", "Playground"),
    ("benchmarking", "Benchmarks"),
    ("recipes", "Recipes"),
    ("custom-files", "Custom recipes and mods"),
    ("recipe-customizations", "Recipe customizations"),
    ("mods", "Mods"),
    ("engines", "Engines"),
    ("models", "Models"),
    ("images", "Images"),
    ("cache", "Engine caches"),
    ("nodes", "Nodes"),
    ("fabric", "Fabric"),
    ("discovery", "Discovery"),
    ("memory", "Memory and GPU"),
    ("oci", "OCI collections"),
    ("settings", "Settings and secrets"),
    ("update", "Upgrades"),
    ("config", "Features"),
    ("oauth", "MCP sign-in grants"),
    ("auth", "Sign-in"),
    ("agent", "Agent downloads"),
    ("sse", "Streams"),
    ("", "Service"),
]


def _openapi() -> dict[str, Any]:
    import warnings

    from spark_pulse.app import create_app

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return create_app().openapi()


def _mcp_tool_by_route() -> dict[str, str]:
    from spark_pulse import mcp_tools

    found: dict[str, str] = {}
    for tool in mcp_tools.TOOLS:
        for route in tool.route_templates():
            found.setdefault(_normal_route(route), tool.name)
    return found


def _normal_route(route: str) -> str:
    return re.sub(r"\{\w+(:path)?\}", "{}", route)


def api_routes() -> str:
    schema = _openapi()
    tools = _mcp_tool_by_route()
    groups: dict[str, list[list[str]]] = {tag: [] for tag, _ in _TAG_ORDER}
    for path, operations in schema["paths"].items():
        if path == "/{filename}":
            continue
        for method, op in operations.items():
            tag = (op.get("tags") or [""])[0]
            text = (op.get("description") or "").strip()
            if not text:
                raise SystemExit(
                    f"{method.upper()} {path} has no docstring: write one at its handler"
                )
            tool = tools.get(_normal_route(f"{method.upper()} {path}"), "")
            groups.setdefault(tag, []).append(
                [
                    f"`{method.upper()}`",
                    f"`{path}`",
                    _sentence(text.split("\n\n")[0]),
                    f"`{tool}`" if tool else "",
                ]
            )
    out: list[str] = []
    for tag, heading in _TAG_ORDER:
        rows = groups.get(tag) or []
        if not rows:
            continue
        out += [
            f"### {heading}",
            "",
            _table(["Method", "Path", "What it does", "MCP tool"], rows),
            "",
        ]
    return "\n".join(out).rstrip()


# ── MCP ──────────────────────────────────────────────────────────────────────


def _tool_flags(tool: Any) -> str:
    if tool.read_only:
        return "read"
    return "destructive" if tool.destructive else "write"


def mcp_tools() -> str:
    from spark_pulse import mcp_tools as catalogue

    rows = []
    for tool in catalogue.TOOLS:
        routes = ", ".join(f"`{r}`" for r in tool.route_templates())
        rows.append(
            [
                f"`{tool.name}`",
                _tool_flags(tool),
                routes,
                _sentence(tool.description),
            ]
        )
    return _table(["Tool", "Kind", "REST route", "What it does"], rows)


def mcp_excluded() -> str:
    from spark_pulse import mcp_tools as catalogue

    rows = [
        [f"`{route}`", reason]
        for route, reason in sorted(catalogue.EXCLUDED_ROUTES.items())
    ]
    return _table(["Route", "Why it is not a tool"], rows)


def mcp_resources() -> str:
    from spark_pulse import mcp_resources as catalogue

    rows = [
        [
            f"`{r.uri}`",
            f"`{r.tool}`",
            "template" if r.is_template else "list",
            r.description,
        ]
        for r in catalogue.RESOURCES + catalogue.TEMPLATES
    ]
    return _table(["URI", "Same as tool", "Kind", "What it is"], rows)


def mcp_prompts() -> str:
    from spark_pulse import mcp_prompts as catalogue

    rows = [
        [
            f"`{p.name}`",
            ", ".join(
                f"`{a.name}`" + (" (required)" if a.required else "")
                for a in p.arguments
            ),
            p.description,
        ]
        for p in catalogue.PROMPTS
    ]
    return _table(["Prompt", "Arguments", "What it does"], rows)


# ── Configuration ────────────────────────────────────────────────────────────


def _flatten(prefix: str, value: Any, out: dict[str, Any]) -> None:
    """Dotted keys, one level of nesting (``docker.shm_size_gb``). Lists and
    mappings under that are one value."""
    if (
        isinstance(value, dict)
        and not prefix.count(".")
        and prefix
        not in (
            "engines",
            "auth_allow",
        )
    ):
        for key, sub in value.items():
            _flatten(f"{prefix}.{key}" if prefix else key, sub, out)
    else:
        out[prefix] = value


def _property_envs() -> dict[str, list[str]]:
    """The environment variables each ``Config`` property reads, found in
    ``config.py`` itself, so a variable added there appears here."""
    source = (ROOT / "spark_pulse" / "config.py").read_text()
    tree = ast.parse(source)
    found: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for func in node.body:
                if not isinstance(func, ast.FunctionDef):
                    continue
                for call in ast.walk(func):
                    if (
                        isinstance(call, ast.Call)
                        and ast.unparse(call.func) in ("os.environ.get", "os.getenv")
                        and call.args
                        and isinstance(call.args[0], ast.Constant)
                        and isinstance(call.args[0].value, str)
                        and call.args[0].value != "SIMULATION_MODE"
                    ):
                        found.setdefault(func.name, []).append(call.args[0].value)
    from spark_pulse import config as config_module

    for field, var in {
        **config_module._ENV_MAP,
        **config_module._ENV_FIELD_VARS,
    }.items():
        found.setdefault(field, [])
        if var not in found[field]:
            found[field].append(var)
    return found


def _env_for(key: str, envs: dict[str, list[str]]) -> str:
    names = list(envs.get(key, []))
    names += [n for n in envs.get(key + "_raw", [])]
    if key == "auth_enabled":
        names = envs.get("auth_enabled_raw", [])
    if key == "control_plane.agent":
        names = envs.get("control_agent", [])
    if key == "control_plane.advertise_url":
        names = envs.get("advertise_url", [])
    if key == "database_url":
        names = ["SPARK_PULSE_DATABASE_URL"]
    if key == "engine_indexes":
        names = envs.get("engine_indexes", [])
    return ", ".join(f"`{n}`" for n in dict.fromkeys(names))


def _value(value: Any) -> str:
    import json

    if value is None:
        return "`null`"
    if value == "" or value == []:
        return "empty"
    if isinstance(value, bool):
        return "`true`" if value else "`false`"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, separators=(", ", ": "))
        return f"`{text}`" if len(text) < 90 else "see below"
    return f"`{value}`"


def _config_rows() -> tuple[list[list[str]], list[list[str]]]:
    import yaml

    from spark_pulse import config_help
    from spark_pulse.config import config
    from spark_pulse.routers import settings

    bundled = yaml.safe_load((ROOT / "spark_pulse" / "config.yaml").read_text())
    editable_now = settings._editable(config)
    editable: dict[str, Any] = {}
    _flatten("", editable_now, editable)
    # `engines.<name>.enabled` is one row for the whole family.
    editable = {k: v for k, v in editable.items() if k != "engines"}
    stored: dict[str, Any] = {}
    _flatten("", bundled, stored)
    stored.pop("engines", None)
    stored.pop("model_sources", None)
    stored.pop("engine_indexes", None)
    envs = _property_envs()

    for block, allowed in (
        ("docker", settings._ALLOWED_DOCKER_KEYS),
        ("mod", settings._ALLOWED_MOD_KEYS),
        ("models", settings._ALLOWED_MODELS_KEYS),
        ("image_registry", settings._ALLOWED_IMAGE_REGISTRY_KEYS),
        ("doctor", settings._ALLOWED_DOCTOR_KEYS),
        ("memory", settings._ALLOWED_MEMORY_KEYS),
    ):
        for key in allowed:
            editable.setdefault(f"{block}.{key}", None)
    editable_keys = set(editable) | {"engines.<name>.enabled"}
    other_keys = (set(stored) | set(config_help.NOT_IN_CONFIG_YAML)) - editable_keys
    other_keys |= {"model_sources"}

    def describe(key: str) -> str:
        text = config_help.HELP.get(key)
        if not text:
            raise SystemExit(
                f"{key} has no description: add it to spark_pulse/config_help.py"
            )
        return text

    editable_rows = []
    for key in sorted(editable_keys, key=_order):
        default = config_help.DEFAULTS.get(key)
        if default is None:
            default = (
                "`true`" if key == "engines.<name>.enabled" else _value(editable[key])
            )
        editable_rows.append([f"`{key}`", default, _env_for(key, envs), describe(key)])

    other_rows = []
    for key in sorted(other_keys, key=_order):
        default = config_help.DEFAULTS.get(key)
        if default is None:
            default = _value(stored.get(key))
        other_rows.append([f"`{key}`", default, _env_for(key, envs), describe(key)])
    return editable_rows, other_rows


def _order(key: str) -> tuple[int, str]:
    """Plain keys first, then each block together."""
    return (1 if "." in key else 0, key)


def config_settings() -> str:
    rows, _ = _config_rows()
    return _table(["Key", "Default", "Environment", "What it does"], rows)


def config_other() -> str:
    _, rows = _config_rows()
    return _table(["Key", "Default", "Environment", "What it does"], rows)


# ── Helper actions ───────────────────────────────────────────────────────────


def _proto_comments() -> dict[str, str]:
    """The comment above each ``message`` in ``helper.proto``."""
    lines = (ROOT / "spark_pulse" / "agent" / "helper.proto").read_text().split("\n")
    found: dict[str, str] = {}
    for index, line in enumerate(lines):
        match = re.match(r"message (\w+) ", line)
        if not match:
            continue
        comment: list[str] = []
        back = index - 1
        while back >= 0 and lines[back].startswith("//"):
            comment.insert(0, lines[back][2:].strip())
            back -= 1
        found[match.group(1)] = " ".join(comment)
    return found


def helper_actions() -> str:
    from spark_pulse.agent import helper_registry

    comments = _proto_comments()
    units = {
        "UNIT_UNSPECIFIED": "any",
        "SERVE": "serve",
        "ACTIONS": "actions",
        "CACHES": "caches",
    }
    platforms = {"LINUX": "Linux", "DARWIN": "macOS", "ANY_PLATFORM": "both"}
    rows = []
    for action in helper_registry.actions():
        comment = comments.get(action.name, "")
        if not comment:
            raise SystemExit(
                f"{action.name} has no comment in helper.proto: write one above its message"
            )
        rows.append(
            [
                f"`{action.name}`",
                f"`{action.capability}`",
                units[action.unit],
                platforms[action.platform],
                ", ".join(f"`{c}`" for c in action.capabilities) or "none",
                ", ".join(f"`{p}`" for p in action.write_paths) or "none",
                "yes" if action.disruptive else "no",
                f"{action.timeout_seconds} s" if action.timeout_seconds else "",
                _sentence(comment),
            ]
        )
    return _table(
        [
            "Request",
            "Capability name",
            "Unit",
            "Platform",
            "Linux capabilities",
            "Writes",
            "Disruptive",
            "Time limit",
            "What it does",
        ],
        rows,
    )


# ── Engine metrics ───────────────────────────────────────────────────────────


def engine_metrics_table() -> str:
    from spark_pulse.tools import engine_metrics as em

    engines = [
        ("vllm", "vLLM"),
        ("sglang", "SGLang"),
        ("llama-cpp", "llama.cpp"),
        ("sglang-diffusion", "SGLang Diffusion"),
        ("vllm-omni", "vLLM-Omni"),
    ]
    fields = [
        ("running", "running"),
        ("waiting", "waiting"),
        ("kv_fraction", "kv_fraction"),
        ("prompt_tokens", "prompt_tokens_total"),
        ("generation_tokens", "generation_tokens_total"),
        ("preemptions", "preemptions_total"),
        ("completed", "completed_total"),
    ]

    def names(candidates: Any) -> str:
        shown = []
        for name in candidates:
            if isinstance(name, str):
                shown.append(f"`{name}`")
            else:
                parts = [f'`{name.name}{{{name.label}="{v}"}}`' for v in name.values]
                shown.append(" + ".join(parts))
        return " then ".join(shown) if shown else "none"

    rows = []
    for attr, label in fields:
        rows.append(
            [f"`{label}`"]
            + [names(getattr(em.METRIC_NAMES[key], attr)) for key, _ in engines]
        )
    return _table(["Reading field"] + [title for _, title in engines], rows)


# ── Recipe fields ────────────────────────────────────────────────────────────


def _schema_type(spec: dict[str, Any]) -> str:
    if "enum" in spec:
        return " or ".join(f"`{v}`" for v in spec["enum"] if not isinstance(v, int))
    kind = spec.get("type", "")
    if "oneOf" in spec:
        kind = " or ".join(
            f"list of {o['items']['type']}s" if o.get("type") == "array" else o["type"]
            for o in spec["oneOf"]
        )
    if kind == "array":
        item = spec.get("items", {}).get("type")
        kind = f"list of {item}s" if item else "list"
    if kind == "object":
        kind = "mapping"
    return str(kind)


def _schema_rows(schema: dict[str, Any], prefix: str = "") -> list[list[str]]:
    required = set(schema.get("required", []))
    rows = []
    for name, spec in schema.get("properties", {}).items():
        path = f"{prefix}{name}"
        default = spec.get("default")
        rows.append(
            [
                f"`{path}`",
                _schema_type(spec),
                "yes" if name in required else "",
                f"`{default}`" if default is not None else "",
                _sentence(spec.get("description", "")),
            ]
        )
        if spec.get("type") == "object" and "properties" in spec:
            rows += _schema_rows(spec, f"{path}.")
        extra = spec.get("additionalProperties")
        if (
            spec.get("type") == "object"
            and isinstance(extra, dict)
            and "properties" in extra
        ):
            rows += _schema_rows(extra, f"{path}.<engine>.")
        if (
            spec.get("type") == "array"
            and spec.get("items", {}).get("type") == "object"
        ):
            rows += _schema_rows(spec["items"], f"{path}[].")
    return rows


def _recipe_fields(name: str) -> str:
    import json

    schema = json.loads(
        (ROOT / "spark_pulse" / "schemas" / f"{name}.schema.json").read_text()
    )
    return _table(
        ["Field", "Type", "Required", "Default", "What it is"], _schema_rows(schema)
    )


def recipe_v1_fields() -> str:
    return _recipe_fields("recipe-v1")


def recipe_v2_fields() -> str:
    return _recipe_fields("recipe-v2")


# ── Pages ────────────────────────────────────────────────────────────────────

BLOCKS: dict[str, tuple[str, Callable[[], str]]] = {
    "cli-commands": ("reference/cli.md", cli_commands),
    "api-routes": ("reference/api.md", api_routes),
    "mcp-tools": ("reference/mcp.md", mcp_tools),
    "mcp-excluded": ("reference/mcp.md", mcp_excluded),
    "mcp-resources": ("reference/mcp.md", mcp_resources),
    "mcp-prompts": ("reference/mcp.md", mcp_prompts),
    "config-settings": ("reference/configuration.md", config_settings),
    "config-other": ("reference/configuration.md", config_other),
    "helper-actions": ("reference/helper.md", helper_actions),
    "recipe-v1-fields": ("reference/recipe-format.md", recipe_v1_fields),
    "recipe-v2-fields": ("reference/recipe-format.md", recipe_v2_fields),
    "engine-metrics": ("engine-metrics.md", engine_metrics_table),
}


def _replace(text: str, name: str, body: str) -> str:
    pattern = re.compile(
        rf"(<!-- generated:{name} -->\n).*?(<!-- /generated:{name} -->)", re.S
    )
    if not pattern.search(text):
        raise SystemExit(f"the page has no generated:{name} markers")
    return pattern.sub(lambda m: m.group(1) + body + "\n" + m.group(2), text, count=1)


def render() -> dict[Path, str]:
    """Every page that has a block, as it should read."""
    pages: dict[Path, str] = {}
    for name, (page, make) in BLOCKS.items():
        path = DOCS / page
        text = pages.get(path) or path.read_text()
        pages[path] = _replace(text, name, make())
    return pages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--check", action="store_true", help="fail when a page is out of date"
    )
    args = parser.parse_args(argv)
    _isolate()
    stale = []
    for path, text in render().items():
        if path.read_text() == text:
            continue
        stale.append(path.relative_to(ROOT))
        if not args.check:
            path.write_text(text)
    if stale and args.check:
        names = ", ".join(str(p) for p in stale)
        print(
            f"out of date: {names}\nrun: python scripts/generate-reference.py",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
