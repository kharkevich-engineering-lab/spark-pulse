"""What the API answers, held against what ``web/src/lib/types.ts`` says.

The SPA types its fetches with a cast: ``json<Deployment>(...)`` believes
whatever the server sends. When a field is renamed, nulled or added on one
side, nothing fails until a page renders ``undefined``. This test asks the
simulation app (three deployments: a Spark, a Spark with the helper, and a
control-only process) for the main read routes and reports every place the
answer and the declared type part ways:

* ``missing``    a field the type requires is absent;
* ``undeclared`` a field is sent that the type does not name;
* ``type``       the value is of another kind than declared.

``tests/web_contract_baseline.json`` lists the disagreements that are known.
It can only shrink: a new disagreement fails the test, and so does an entry
that no longer happens (delete it, that is the point). Simulation answers
come out empty for some routes, so a route with nothing in it checks nothing;
``UNCHECKED_ROUTES`` names the ones left, so none passes quietly.
"""

from __future__ import annotations

import ast
import importlib
import json
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools

from spark_pulse.app import create_app
from tests import ts_types

BASELINE = Path(__file__).with_name("web_contract_baseline.json")

DECLS = ts_types.load()

#: (route, TypeScript type of the body). ``{...}`` takes its value from the
#: first item of a list route read earlier in the same scenario.
ROUTES: list[tuple[str, str]] = [
    ("/api/config", "AppConfig"),
    ("/api/settings", "Settings"),
    ("/api/recipes", "RecipeSummary[]"),
    ("/api/recipes/{recipe}", "RecipeDetail"),
    ("/api/mods", "ModSummary[]"),
    ("/api/deployments", "Deployment[]"),
    ("/api/deployments/{deployment}", "Deployment"),
    ("/api/nodes", "ClusterNode[]"),
    ("/api/nodes/{node}/health", "NodeHealth"),
    ("/api/nodes/{node}/doctor", "DoctorReport"),
    ("/api/nodes/{node}/helper", "NodeHelper"),
    ("/api/nodes/diagnostics", "{findings: NodeFinding[]}"),
    ("/api/memory", "MemoryResponse"),
    ("/api/cache", "CacheResponse"),
    ("/api/engines", "EngineListResponse"),
    ("/api/models", "{models: ModelEntry[]}"),
    ("/api/images", "{images: ImageEntry[]}"),
    ("/api/fabric", "FabricResponse"),
]

#: Read-only POSTs the SPA types: the plan for a run that has not started.
#: Earlier scenarios' runs still hold the simulated nodes' memory, and a run
#: that names no node is refused (400) when none has room; the plan's shape is
#: what is checked here, so the memory fit is skipped.
PLAN_BODY = {"recipe_id": "{recipe}", "params": {}, "skip_memory_fit": True}

#: Routes whose answer was empty (or not offered) in every scenario, so none of
#: their fields was checked. It can only shrink; none is unchecked today.
UNCHECKED_ROUTES: list[str] = []

SCENARIOS = {
    "default": {},
    "spark-with-helper": {"SPARK_PULSE_SIM_PROFILE": "spark-with-helper"},
    "control-only": {"SPARK_PULSE_CONTROL_AGENT": "off"},
    # The default fleet is a healthy install with nothing to diagnose; this one
    # has a finding for the diagnostics route to answer with.
    "duplicate-id": {"SPARK_PULSE_SIM_FLEET": "duplicate-id"},
    # Connected simulated agents: what a user sees on `spark-pulse start`.
    "connected-agents": {"SPARK_PULSE_SIM_AGENTS": "1"},
}


def _simulated_modules() -> list[str]:
    """Every module the package swaps for its mock twin, read from its source."""
    tree = ast.parse(Path(tools.__file__).read_text())
    return [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "spark_pulse.mock"
        for alias in node.names
    ]


@pytest.fixture(autouse=True)
def simulated_tools(monkeypatch):
    """This survey reads the simulation, whatever ran before it.

    A test that imports ``spark_pulse.tools.recipes`` (the real module) rebinds
    ``tools.recipes`` to it for the rest of the process, and a router imported
    afterwards (``from spark_pulse.tools import mods``) keeps the real one, so
    which answers the survey saw depended on test order. Each swapped module is
    pointed at its mock twin here, in the package and in every module that
    holds the real one, and put back afterwards.
    """
    for name in _simulated_modules():
        mock = importlib.import_module(f"spark_pulse.mock.{name}")
        try:
            real = importlib.import_module(f"spark_pulse.tools.{name}")
        except ImportError:
            real = None
        monkeypatch.setattr(tools, name, mock)
        if real is None or real is mock:
            continue
        for module in list(sys.modules.values()):
            if module is None or not getattr(module, "__name__", "").startswith(
                "spark_pulse.routers"
            ):
                continue
            for attr, value in list(vars(module).items()):
                if value is real:
                    monkeypatch.setattr(module, attr, mock)


def parse_type(text: str):
    """A type written the way ROUTES writes it: ``Name``, ``Name[]`` or ``{k: Name[]}``."""
    text = text.strip()
    if text.endswith("[]"):
        return ("array", parse_type(text[:-2]))
    if text.startswith("{"):
        fields = {}
        for part in text.strip("{}").split(","):
            key, _, inner = part.partition(":")
            fields[key.strip()] = (False, parse_type(inner))
        return ("object", fields, [])
    return ("ref", text)


def kind_of(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def accepts(node, value) -> bool:
    """Whether ``value`` has the shape of ``node``, looking no deeper than its kind."""
    tag = node[0]
    if tag == "any":
        return True
    if tag == "union":
        return any(accepts(alt, value) for alt in node[1])
    if tag == "lit":
        return value == node[1]
    if tag == "ref":
        target = DECLS.get(node[1])
        return True if target is None else accepts(target, value)
    if tag in ("string", "number", "boolean", "null", "undefined"):
        return kind_of(value) == tag
    if tag == "array":
        return isinstance(value, list)
    return isinstance(value, dict)  # object, record


def check(node, value, path: str, found: set[str]) -> None:
    tag = node[0]
    if tag == "ref":
        target = DECLS.get(node[1])
        if target is None:
            return
        if target[0] == "object":
            path = node[1]
        check(target, value, path, found)
        return
    if tag == "union":
        matches = [alt for alt in node[1] if accepts(alt, value)]
        if not matches:
            found.add(f"{path}: type {kind_of(value)} is not {describe(node)}")
        else:
            for alt in matches:
                if alt[0] in ("object", "ref", "array", "record"):
                    check(alt, value, path, found)
        return
    if tag == "array":
        if not isinstance(value, list):
            found.add(f"{path}: type {kind_of(value)} is not an array")
            return
        for item in value:
            check(node[1], item, f"{path}[]", found)
        return
    if tag == "record":
        if not isinstance(value, dict):
            found.add(f"{path}: type {kind_of(value)} is not an object")
            return
        for item in value.values():
            check(node[1], item, f"{path}{{}}", found)
        return
    if tag == "object":
        if not isinstance(value, dict):
            found.add(f"{path}: type {kind_of(value)} is not an object")
            return
        fields = flatten(node)
        for name, (optional, inner) in fields.items():
            if name not in value:
                if not optional:
                    found.add(f"{path}.{name}: missing")
                continue
            check(inner, value[name], f"{path}.{name}", found)
        for name in value:
            if name not in fields:
                found.add(f"{path}.{name}: undeclared")
        return
    if tag in ("any", "lit"):
        if not accepts(node, value):
            found.add(f"{path}: type {kind_of(value)} is not {describe(node)}")
        return
    if not accepts(node, value):
        found.add(f"{path}: type {kind_of(value)} is not {describe(node)}")


def flatten(node) -> dict:
    fields: dict = {}
    for parent in node[2]:
        target = DECLS.get(parent)
        if target:
            fields.update(flatten(target))
    fields.update(node[1])
    return fields


def describe(node) -> str:
    tag = node[0]
    if tag == "union":
        return " | ".join(describe(a) for a in node[1])
    if tag == "lit":
        return json.dumps(node[1])
    if tag == "ref":
        return node[1]
    if tag == "array":
        return describe(node[1]) + "[]"
    return tag


def first_id(client: TestClient, route: str) -> str | None:
    body = client.get(route).json()
    return body[0]["id"] if isinstance(body, list) and body else None


def survey(monkeypatch, env: dict[str, str]) -> tuple[set[str], list[str]]:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # The registry is seeded from the fleet the environment names.
    from spark_pulse.mock import node_registry as simulated_registry

    simulated_registry.reset()
    found: set[str] = set()
    empty: list[str] = []
    with TestClient(create_app()) as client:
        ids = {
            "recipe": first_id(client, "/api/recipes"),
            "node": first_id(client, "/api/nodes"),
        }
        # Simulation has no run until one is asked for; without it every
        # Deployment field would go unchecked.
        if ids["recipe"]:
            started = client.post(
                "/api/deployments", json={"recipe_id": ids["recipe"], "params": {}}
            )
            ids["deployment"] = (
                started.json().get("id") if started.status_code == 200 else None
            )
        for route, type_text in ROUTES:
            wants = re.findall(r"\{(\w+)\}", route)
            if any(ids.get(w) is None for w in wants):
                empty.append(route)
                continue
            url = route.format(**ids)
            response = client.get(url)
            if (
                response.status_code == 409
            ):  # a node that cannot be examined has no report
                empty.append(route)
                continue
            if response.status_code != 200:
                found.add(
                    f"GET {route}: answered {response.status_code} {response.text[:300]}"
                )
                continue
            body = response.json()
            if body in ([], {}) or (
                isinstance(body, dict)
                and all(v in ([], {}, None) for v in body.values())
            ):
                empty.append(route)
            check(parse_type(type_text), body, "", found)
        if ids["recipe"]:
            body = json.loads(json.dumps(PLAN_BODY).replace("{recipe}", ids["recipe"]))
            response = client.post("/api/deployments/plan", json=body)
            if response.status_code == 200:
                check(("ref", "DeployPlan"), response.json(), "", found)
            else:
                found.add(
                    f"POST /api/deployments/plan: answered {response.status_code} {response.text[:300]}"
                )
    return found, empty


def test_the_api_answers_what_types_ts_declares(monkeypatch):
    found: set[str] = set()
    unchecked: set[str] | None = None
    for env in SCENARIOS.values():
        with monkeypatch.context() as scoped:
            seen, empty = survey(scoped, env)
        found |= seen
        # Unchecked means unchecked everywhere: one scenario with data is enough.
        unchecked = set(empty) if unchecked is None else unchecked & set(empty)
    assert sorted(unchecked or ()) == sorted(UNCHECKED_ROUTES), (
        "Routes the survey read but found nothing in, in every scenario, differ "
        f"from UNCHECKED_ROUTES. Now unchecked: {sorted(unchecked or ())}. The "
        "list only shrinks: a route with no data checks no field, so give "
        "simulation something to answer with rather than add one here."
    )
    baseline = set(json.loads(BASELINE.read_text()))
    new = sorted(found - baseline)
    gone = sorted(baseline - found)
    assert not new, (
        "The API and web/src/lib/types.ts disagree in a way not yet known. "
        "Fix the type or the response:\n  " + "\n  ".join(new)
    )
    assert not gone, (
        "These known disagreements no longer happen. Delete them from "
        "tests/web_contract_baseline.json, which only ever shrinks:\n  "
        + "\n  ".join(gone)
    )


def test_the_survey_reads_something():
    """A survey of empty answers would pass for the wrong reason."""
    assert DECLS["Deployment"][0] == "object"
    assert "mods" in flatten(DECLS["RecipeSummary"])


def test_the_checker_names_each_kind_of_disagreement(monkeypatch):
    """The three reports, on a type small enough to read."""
    monkeypatch.setitem(
        DECLS,
        "Probe",
        ("object", {"a": (False, ("string",)), "b": (True, ("number",))}, []),
    )
    found: set[str] = set()
    check(("ref", "Probe"), {"b": "x", "c": 1}, "", found)
    assert found == {
        "Probe.a: missing",
        "Probe.b: type string is not number",
        "Probe.c: undeclared",
    }


def test_a_union_with_null_accepts_null_and_the_value():
    node = ("union", [("number",), ("null",)])
    found: set[str] = set()
    check(node, None, "x", found)
    check(node, 3, "x", found)
    assert not found
    check(node, "3", "x", found)
    assert found == {"x: type string is not number | null"}


def test_a_function_typed_property_with_several_parameters_is_one_property():
    decls = ts_types.Parser(
        ts_types._tokens(
            ts_types._strip_comments(
                "export interface Probe { on: (a: string, b: number) => void; next?: string; "
                "once: (e: Event) => Promise<void>; after: number }"
            )
        )
    ).declarations()
    fields = ts_types.fields_of(decls, "Probe")
    assert list(fields) == ["on", "next", "once", "after"]
    assert fields["next"][0] is True
    assert fields["after"] == (False, ("number",))
