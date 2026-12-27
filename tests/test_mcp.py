"""The MCP endpoint: both protocol eras, the tool catalogue and its auth.

Everything here goes through the real app in simulation mode. A tool call is
an in-process request against the app's own REST API, so these exercise the
same path a client does — down to the auth middleware recognising the inner
request — rather than a recording stand-in for it.

Revision 2026-07-28 ("modern") is stateless: version and capabilities ride
in every request's ``_meta`` and are mirrored into headers the server checks.
2025-11-25 and earlier ("legacy") open with ``initialize``. The endpoint
serves both, because clients in the wild speak both.
"""

from __future__ import annotations

import asyncio
import base64
import re

import pytest
from fastapi.testclient import TestClient

from spark_pulse import mcp_auth, mcp_http, mcp_tools
from spark_pulse.app import create_app
from spark_pulse.config import config
from spark_pulse.mcp_tools import TOOLS, TOOLS_BY_NAME, Tool, validate_arguments

MODERN = "2026-07-28"
ENDPOINT = f"/{mcp_http.MCP_PATH}"


@pytest.fixture
def client():
    with TestClient(create_app()) as test_client:
        yield test_client


def modern(client, method, params=None, *, headers=None, name=None, meta=None):
    """POST one modern request, headers mirrored as a conforming client does."""
    params = dict(params or {})
    params["_meta"] = (
        meta
        if meta is not None
        else {
            "io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        }
    )
    sent = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": method,
    }
    if name is not None:
        sent["Mcp-Name"] = name
    sent.update(headers or {})
    sent = {k: v for k, v in sent.items() if v is not None}
    return client.post(
        ENDPOINT,
        json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
        headers=sent,
    )


def call(client, tool, arguments=None):
    response = modern(
        client, "tools/call", {"name": tool, "arguments": arguments or {}}, name=tool
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def legacy(client, method, params=None, *, version="2025-11-25", req_id=1):
    headers = {"MCP-Protocol-Version": version} if version else {}
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if req_id is not None:
        body["id"] = req_id
    return client.post(ENDPOINT, json=body, headers=headers)


# ── The catalogue ────────────────────────────────────────────────────────────


class TestCatalogue:
    def test_names_are_unique(self):
        names = [tool.name for tool in TOOLS]
        assert len(names) == len(set(names))

    @pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
    def test_every_tool_is_described_and_its_schema_is_closed(self, tool):
        assert re.fullmatch(r"[a-z][a-z0-9_]*", tool.name)
        assert tool.title and tool.description
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(tool.required) <= set(tool.properties)
        assert set(tool.query) <= set(tool.properties)
        for prop in tool.properties.values():
            assert prop.get("type") and prop.get("description")

    @pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
    def test_every_path_argument_is_a_property(self, tool):
        templates = (
            [tool.path]
            if isinstance(tool.path, str)
            else [r.split(" ", 1)[1].removeprefix("/api") for r in tool.routes]
        )
        for template in templates:
            for name in re.findall(r"\{(\w+)", template):
                assert name in tool.properties

    @pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
    def test_annotations_match_the_method(self, tool):
        notes = tool.annotations
        assert notes["title"] == tool.title
        if tool.method == "GET":
            assert notes["readOnlyHint"] is True
        if tool.method == "DELETE":
            assert notes["readOnlyHint"] is False
            assert notes["destructiveHint"] is True
        if notes["readOnlyHint"]:
            assert "destructiveHint" not in notes

    def test_the_list_is_in_a_fixed_order(self, client):
        first = modern(client, "tools/list").json()["result"]["tools"]
        again = modern(client, "tools/list").json()["result"]["tools"]
        assert [t["name"] for t in first] == [t["name"] for t in again]
        assert [t["name"] for t in first] == [t.name for t in TOOLS]


class TestRequests:
    def test_a_path_route_keeps_its_slashes_and_others_are_quoted(self):
        method, path, query, body = TOOLS_BY_NAME["get_recipe"].request(
            {"recipe_id": "bundled/qwen3.8-27b"}
        )
        assert (method, path) == ("GET", "/recipes/bundled/qwen3.8-27b")
        _m, path, _q, _b = TOOLS_BY_NAME["get_deployment"].request({"id": "a b?"})
        assert path == "/deployments/a%20b%3F"

    def test_lists_join_with_commas_and_booleans_are_lowercase(self):
        _m, path, query, body = TOOLS_BY_NAME["get_model_presence"].request(
            {"model_id": "org/m", "nodes": ["10.0.0.1", "10.0.0.2"], "deep": True}
        )
        assert path == "/models/org/m/presence"
        assert query == {"nodes": "10.0.0.1,10.0.0.2", "deep": "true"}
        assert body == {}

    def test_the_rest_of_the_arguments_are_the_body(self):
        _m, _p, _q, body = TOOLS_BY_NAME["create_deployment"].request(
            {"recipe_id": "r", "nodes": ["a", "b"], "engine": "vllm", "model": None}
        )
        assert body == {"recipe_id": "r", "nodes": ["a", "b"], "engine": "vllm"}

    def test_a_named_argument_or_a_builder_can_be_the_body(self):
        _m, _p, _q, body = TOOLS_BY_NAME["update_settings"].request(
            {"changes": {"x": 1}}
        )
        assert body == {"x": 1}
        _m, _p, _q, body = TOOLS_BY_NAME["set_secret"].request(
            {"key": "hf_token", "value": "t"}
        )
        assert body == {"hf_token": "t"}
        _m, _p, _q, body = TOOLS_BY_NAME["stop_deployment"].request({"id": "x"})
        assert body is None

    def test_stopping_and_removing_a_run_are_two_tools(self):
        """A retried stop must not be able to delete a run's history."""
        stop = TOOLS_BY_NAME["stop_deployment"]
        remove = TOOLS_BY_NAME["remove_deployment"]
        assert stop.idempotent and not remove.idempotent
        assert stop.request({"id": "x"})[:3] == ("DELETE", "/deployments/x", {})
        assert remove.request({"id": "x", "remove": True})[:3] == (
            "DELETE",
            "/deployments/x",
            {"remove": "true"},
        )

    def test_a_removal_has_to_say_so(self):
        from spark_pulse.mcp_tools import validate_arguments

        remove = TOOLS_BY_NAME["remove_deployment"]
        assert validate_arguments(remove, {"id": "x"})
        assert validate_arguments(remove, {"id": "x", "remove": False})
        assert validate_arguments(remove, {"id": "x", "remove": True}) is None

    def test_an_optional_argument_chooses_the_route(self):
        tool = TOOLS_BY_NAME["model_download_status"]
        assert tool.request({})[1] == "/models/downloads"
        assert tool.request({"job_id": "j1"})[1] == "/models/downloads/j1"


class TestValidation:
    tool = Tool(
        "t",
        "T",
        "test",
        "POST",
        "/t",
        properties={
            "s": {"type": "string", "description": "s", "enum": ["a", "b"]},
            "n": {"type": "integer", "description": "n"},
            "f": {"type": "number", "description": "f"},
            "l": {"type": "array", "items": {"type": "string"}, "description": "l"},
        },
        required=("s",),
    )

    @pytest.mark.parametrize(
        "args,problem",
        [
            ({"s": "a"}, None),
            ({"s": "a", "n": 2.0, "f": 1}, None),
            ({"s": "a", "l": None}, None),
            ([], "must be an object"),
            ({"s": "a", "x": 1}, "unknown argument(s): x"),
            ({}, "missing required argument(s): s"),
            ({"s": "c"}, "s must be one of a, b"),
            ({"s": "a", "n": True}, "n must be an integer"),
            ({"s": "a", "n": 1.5}, "n must be an integer"),
            ({"s": 1}, "s must be a string"),
            ({"s": "a", "l": ["x", 2]}, "every item of l must be string"),
        ],
    )
    def test_arguments(self, args, problem):
        found = validate_arguments(self.tool, args)
        if problem is None:
            assert found is None
        else:
            assert problem in found


# ── Every REST route has a tool ──────────────────────────────────────────────


def _routes(app) -> set[str]:
    """``METHOD /api/...`` for every REST route, read from the OpenAPI schema:
    included routers are not flattened into ``app.routes`` any more, and the
    schema is the one list of what the API answers."""
    found = set()
    for path, operations in app.openapi()["paths"].items():
        if not path.startswith("/api/"):
            continue
        for method in operations:
            found.add(_normalised(f"{method.upper()} {path}"))
    return found


def _normalised(template: str) -> str:
    """A route's shape: what a parameter is called is the router's business."""
    return re.sub(r"\{\w+(:path)?\}", "{}", template)


class TestCoverage:
    """MCP should be able to do whatever the REST API can. A route added
    without a tool, and without a reason in ``EXCLUDED_ROUTES``, fails here
    instead of quietly being missing from every assistant."""

    def test_the_route_list_is_not_empty(self):
        """An empty list would make every check below pass vacuously."""
        assert len(_routes(create_app())) > 100

    def test_every_route_has_a_tool_or_a_reason(self):
        app = create_app()
        offered = {
            _normalised(route) for tool in TOOLS for route in tool.route_templates()
        }
        excluded = {_normalised(route) for route in mcp_tools.EXCLUDED_ROUTES}
        missing = sorted(_routes(app) - offered - excluded)
        assert missing == [], f"routes with no MCP tool: {missing}"

    def test_every_tool_names_a_route_that_exists(self):
        routes = _routes(create_app())
        for tool in TOOLS:
            for route in tool.route_templates():
                assert _normalised(route) in routes, f"{tool.name}: {route}"

    def test_every_exclusion_is_a_real_route_with_a_reason(self):
        routes = _routes(create_app())
        for route, reason in mcp_tools.EXCLUDED_ROUTES.items():
            assert _normalised(route) in routes
            assert reason


# ── Modern (2026-07-28) ──────────────────────────────────────────────────────


class TestDiscover:
    def test_discover_says_what_this_server_is(self, client):
        response = modern(client, "server/discover")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["resultType"] == "complete"
        assert result["supportedVersions"][0] == MODERN
        assert "2025-11-25" in result["supportedVersions"]
        assert result["capabilities"] == {
            "tools": {"listChanged": False},
            "resources": {"subscribe": True, "listChanged": False},
            "prompts": {"listChanged": False},
            "completions": {},
            "extensions": {"io.modelcontextprotocol/tasks": {}},
        }
        assert result["instructions"]
        assert result["ttlMs"] >= 0 and result["cacheScope"] == "public"
        info = result["_meta"]["io.modelcontextprotocol/serverInfo"]
        assert info["name"] == "spark-pulse" and info["version"]

    def test_discover_without_meta_still_answers(self, client):
        result = legacy(client, "server/discover", version=None).json()["result"]
        assert result["supportedVersions"]
        assert result["resultType"] == "complete"


class TestModernLists:
    def test_tools_list_is_complete_and_cacheable(self, client):
        result = modern(client, "tools/list").json()["result"]
        assert result["resultType"] == "complete"
        assert result["ttlMs"] == mcp_http.TOOLS_TTL_MS
        assert result["cacheScope"] == "public"
        assert "io.modelcontextprotocol/serverInfo" in result["_meta"]
        tool = next(t for t in result["tools"] if t["name"] == "get_recipe")
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["inputSchema"]["required"] == ["recipe_id"]

    def test_a_cursor_is_invalid_because_there_is_one_page(self, client):
        response = modern(client, "tools/list", {"cursor": "x"})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32602

    @pytest.mark.parametrize(
        "method,key",
        [
            ("resources/list", "resources"),
            ("resources/templates/list", "resourceTemplates"),
            ("prompts/list", "prompts"),
        ],
    )
    def test_resources_and_prompts_are_listed_and_cacheable(self, client, method, key):
        result = modern(client, method).json()["result"]
        assert result[key]
        assert result["ttlMs"] >= 0 and result["cacheScope"] == "public"


class TestModernValidation:
    def test_a_missing_version_header_is_a_header_mismatch(self, client):
        response = modern(client, "tools/list", headers={"MCP-Protocol-Version": None})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32020

    def test_a_version_header_that_disagrees_is_refused(self, client):
        response = modern(
            client, "tools/list", headers={"MCP-Protocol-Version": "2025-11-25"}
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32020

    def test_the_method_header_must_be_there_and_agree(self, client):
        missing = modern(client, "tools/list", headers={"Mcp-Method": None})
        wrong = modern(client, "tools/list", headers={"Mcp-Method": "tools/call"})
        for response in (missing, wrong):
            assert response.status_code == 400
            assert response.json()["error"]["code"] == -32020

    def test_the_name_header_must_be_there_and_agree(self, client):
        params = {"name": "list_recipes", "arguments": {}}
        missing = modern(client, "tools/call", params)
        wrong = modern(client, "tools/call", params, name="get_memory")
        for response in (missing, wrong):
            assert response.status_code == 400
            assert response.json()["error"]["code"] == -32020

    def test_a_base64_name_header_is_decoded_before_comparing(self, client):
        encoded = "=?base64?" + base64.b64encode(b"list_recipes").decode() + "?="
        response = modern(
            client,
            "tools/call",
            {"name": "list_recipes", "arguments": {}},
            name=encoded,
        )
        assert response.status_code == 200
        assert response.json()["result"]["isError"] is False

    def test_a_malformed_base64_name_is_a_mismatch(self, client):
        response = modern(
            client,
            "tools/call",
            {"name": "list_recipes", "arguments": {}},
            name="=?base64?!!!?=",
        )
        assert response.json()["error"]["code"] == -32020

    def test_an_unsupported_version_lists_the_supported_ones(self, client):
        meta = {
            "io.modelcontextprotocol/protocolVersion": "1900-01-01",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        response = modern(
            client,
            "tools/list",
            meta=meta,
            headers={"MCP-Protocol-Version": "1900-01-01"},
        )
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == -32022
        assert error["data"]["requested"] == "1900-01-01"
        assert MODERN in error["data"]["supported"]

    def test_capabilities_are_required(self, client):
        meta = {"io.modelcontextprotocol/protocolVersion": MODERN}
        response = modern(client, "tools/list", meta=meta)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32602

    def test_an_unknown_method_is_a_404(self, client):
        response = modern(client, "logging/setLevel")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == -32601

    def test_ping_and_initialize_are_not_modern_methods(self, client):
        assert modern(client, "ping").status_code == 404

    def test_an_unknown_tool_is_a_protocol_error(self, client):
        response = modern(
            client, "tools/call", {"name": "nope", "arguments": {}}, name="nope"
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32602
        assert "Unknown tool" in response.json()["error"]["message"]

    def test_a_call_with_no_tool_name_is_invalid(self, client):
        response = legacy(client, "tools/call", {"arguments": {}})
        assert response.json()["error"]["code"] == -32602

    def test_a_request_with_a_null_id_is_invalid(self, client):
        response = client.post(
            ENDPOINT, json={"jsonrpc": "2.0", "id": None, "method": "tools/list"}
        )
        assert response.json()["error"]["code"] == -32600

    def test_params_must_be_an_object(self, client):
        response = client.post(
            ENDPOINT,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": [1]},
        )
        assert response.json()["error"]["code"] == -32602


class TestModernToolCalls:
    def test_a_result_is_text_and_structured(self, client):
        result = call(client, "list_recipes")
        assert result["resultType"] == "complete"
        assert result["isError"] is False
        assert isinstance(result["structuredContent"], list)
        assert result["content"][0]["type"] == "text"
        assert "io.modelcontextprotocol/serverInfo" in result["_meta"]

    def test_a_refusal_carries_the_rest_apis_own_reason(self, client):
        result = call(client, "get_recipe", {"recipe_id": "no-such-recipe"})
        assert result["isError"] is True
        assert result["structuredContent"] == {
            "status": 404,
            "detail": "Recipe 'no-such-recipe' not found",
        }
        assert "not found" in result["content"][0]["text"]

    def test_create_passes_every_knob_through(self, client):
        """`nodes`, `engine` and the rest used to be dropped, so a multi-node
        run could not be deployed over MCP at all."""
        result = call(
            client,
            "create_deployment",
            {"recipe_id": "no-such-recipe", "nodes": ["10.0.0.1", "10.0.0.2"]},
        )
        assert result["isError"] is True
        assert result["structuredContent"]["status"] == 404

    def test_bad_arguments_are_a_tool_error_the_model_can_fix(self, client):
        result = call(client, "get_recipe", {"name": "x"})
        assert result["isError"] is True
        assert "unknown argument(s): name" in result["content"][0]["text"]

    def test_a_plain_text_answer_is_returned_as_text(self, client, monkeypatch):
        import httpx

        async def text_response(app, tool, args, principal=None):
            return httpx.Response(200, text="plain words")

        monkeypatch.setattr(mcp_http, "_rest", text_response)
        result = call(client, "get_config")
        assert result["content"][0]["text"] == "plain words"
        assert "structuredContent" not in result

    def test_an_app_that_raises_is_a_tool_error(self, client, monkeypatch):
        async def boom(app, tool, args, principal=None):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(mcp_http, "_rest", boom)
        result = call(client, "get_config")
        assert result["isError"] is True
        assert "kaboom" in result["content"][0]["text"]

    async def test_a_slow_call_finishes_in_the_background(self, monkeypatch):
        """A timeout ends the wait, not the work: a deploy cancelled halfway
        would leave nodes in a state nobody asked for."""
        import dataclasses

        import httpx

        finished = asyncio.Event()

        async def slow(app, tool, args, principal=None):
            await asyncio.sleep(0.05)
            finished.set()
            return httpx.Response(200, json={"done": True})

        quick = dataclasses.replace(TOOLS_BY_NAME["get_config"], timeout=0.001)
        monkeypatch.setitem(mcp_http.TOOLS_BY_NAME, "get_config", quick)
        monkeypatch.setattr(mcp_http, "_rest", slow)

        result = await mcp_http.call_tool(None, "get_config", {}, version=MODERN)

        assert result["isError"] is False
        assert "still running" in result["content"][0]["text"]
        assert mcp_http._BACKGROUND
        await asyncio.wait_for(finished.wait(), 1)

    def test_probe_node_outbound_checks_a_node_through_its_route(self, client):
        peer = client.get("/api/nodes").json()[1]
        result = call(client, "probe_node_outbound", {"node_id": peer["id"]})
        assert result["isError"] is False, result
        body = result["structuredContent"]
        assert body["huggingface"] in ("reachable", "unreachable", "unknown")
        missing = call(client, "probe_node_outbound", {"node_id": "no-such"})
        assert missing["isError"] is True

    def test_update_node_carries_schedulable_and_the_refusal(self, client):
        assert "schedulable" in TOOLS_BY_NAME["update_node"].description
        nodes = client.get("/api/nodes").json()
        peer = next(n for n in nodes if not n["is_control_plane"])
        control = next(n for n in nodes if n["is_control_plane"])
        off = call(
            client,
            "update_node",
            {"node_id": peer["id"], "changes": {"schedulable": False}},
        )
        assert off["isError"] is False, off
        assert off["structuredContent"]["schedulable"] is False
        # The peer is out, so the control node is the last one taking runs.
        refused = call(
            client,
            "update_node",
            {"node_id": control["id"], "changes": {"schedulable": False}},
        )
        assert refused["isError"] is True
        assert "schedulable" in refused["content"][0]["text"]
        back = call(
            client,
            "update_node",
            {"node_id": peer["id"], "changes": {"schedulable": True}},
        )
        assert back["structuredContent"]["schedulable"] is True

    def test_the_real_simulation_answers_through_several_tools(self, client):
        for tool, args in [
            ("list_deployments", {}),
            ("list_nodes", {}),
            ("get_memory", {}),
            ("list_engines", {}),
            ("get_settings", {}),
            ("model_download_status", {}),
        ]:
            result = call(client, tool, args)
            assert result["isError"] is False, (tool, result)


# ── Legacy (2025-11-25 and earlier) ──────────────────────────────────────────


class TestLegacy:
    @pytest.mark.parametrize("version", ["2025-11-25", "2025-06-18", "2025-03-26"])
    def test_initialize_echoes_a_version_it_knows(self, client, version):
        response = legacy(
            client,
            "initialize",
            {"protocolVersion": version, "capabilities": {}, "clientInfo": {}},
            version=None,
        )
        result = response.json()["result"]
        assert result["protocolVersion"] == version
        assert result["serverInfo"]["name"] == "spark-pulse"
        # Subscriptions come through subscriptions/listen, which 2025 has not;
        # the Tasks extension is 2026's.
        assert result["capabilities"] == {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
            "completions": {},
        }
        assert "mcp-session-id" not in response.headers

    def test_initialize_offers_the_newest_legacy_version_otherwise(self, client):
        response = legacy(
            client, "initialize", {"protocolVersion": "2099-01-01"}, version=None
        )
        assert response.json()["result"]["protocolVersion"] == "2025-11-25"

    def test_the_initialized_notification_is_accepted_with_no_body(self, client):
        response = legacy(client, "notifications/initialized", req_id=None)
        assert response.status_code == 202
        assert response.content == b""

    def test_a_client_response_is_accepted_and_ignored(self, client):
        response = client.post(ENDPOINT, json={"jsonrpc": "2.0", "id": 3, "result": {}})
        assert response.status_code == 202

    def test_ping(self, client):
        assert legacy(client, "ping").json()["result"] == {}

    def test_tools_list_has_no_modern_fields(self, client):
        result = legacy(client, "tools/list").json()["result"]
        assert "resultType" not in result and "ttlMs" not in result
        assert len(result["tools"]) == len(TOOLS)

    def test_structured_content_arrived_in_2025_06_18(self, client):
        params = {"name": "get_settings", "arguments": {}}
        old = legacy(client, "tools/call", params, version="2025-03-26").json()
        new = legacy(client, "tools/call", params, version="2025-06-18").json()
        assert "structuredContent" not in old["result"]
        assert isinstance(new["result"]["structuredContent"], dict)

    def test_a_list_result_is_not_structured_before_2026(self, client):
        params = {"name": "list_recipes", "arguments": {}}
        result = legacy(client, "tools/call", params).json()["result"]
        assert "structuredContent" not in result
        assert result["isError"] is False

    def test_a_headerless_request_is_2025_03_26(self, client):
        response = legacy(client, "tools/list", version=None)
        assert response.status_code == 200

    def test_a_legacy_error_is_answered_with_200(self, client):
        response = legacy(client, "nope/nope")
        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32601

    def test_a_modern_header_without_meta_is_refused(self, client):
        response = legacy(client, "tools/list", version=MODERN)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32602

    def test_an_unknown_header_version_is_refused(self, client):
        response = legacy(client, "tools/list", version="2023-01-01")
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32022


class TestTransport:
    def test_a_browser_navigating_here_gets_the_app(
        self, client, monkeypatch, tmp_path
    ):
        """`/mcp` was a page once; the SPA redirects it to Settings → Access.

        The UI is stood up here: it is build output the Python job never
        builds."""
        from spark_pulse import app as app_module

        index = tmp_path / "index.html"
        index.write_text("<!doctype html><title>Spark Pulse</title>")
        monkeypatch.setattr(app_module, "_UI_DIR", tmp_path)
        monkeypatch.setattr(app_module, "_INDEX_FILE", index)
        response = client.get(ENDPOINT, headers={"Accept": "text/html,*/*"})
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]

    def test_get_and_delete_are_405(self, client):
        for method in ("GET", "DELETE"):
            response = client.request(method, ENDPOINT)
            assert response.status_code == 405
            assert response.headers["allow"] == "POST"

    def test_a_body_that_is_not_json_is_a_parse_error(self, client):
        response = client.post(
            ENDPOINT, content=b"{not json", headers={"content-type": "application/json"}
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32700

    def test_a_legacy_batch_is_answered_as_a_list(self, client):
        response = client.post(
            ENDPOINT,
            json=[
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ],
        )
        assert response.status_code == 200
        assert [r["id"] for r in response.json()] == [1, 2]

    def test_a_batch_of_notifications_is_202(self, client):
        response = client.post(
            ENDPOINT, json=[{"jsonrpc": "2.0", "method": "notifications/initialized"}]
        )
        assert response.status_code == 202

    def test_a_modern_or_empty_batch_is_refused(self, client):
        modern_batch = client.post(
            ENDPOINT,
            json=[{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
            headers={"MCP-Protocol-Version": MODERN},
        )
        empty = client.post(ENDPOINT, json=[])
        for response in (modern_batch, empty):
            assert response.status_code == 400
            assert response.json()["error"]["code"] == -32600

    @pytest.mark.parametrize("version", ["2025-06-18", "2025-11-25"])
    def test_a_batch_from_a_revision_that_removed_them_is_refused(
        self, client, version
    ):
        response = client.post(
            ENDPOINT,
            json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
            headers={"MCP-Protocol-Version": version},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32600

    def test_a_batch_that_says_2025_03_26_is_served(self, client):
        response = client.post(
            ENDPOINT,
            json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
            headers={"MCP-Protocol-Version": "2025-03-26"},
        )
        assert response.json() == [{"jsonrpc": "2.0", "id": 1, "result": {}}]

    def test_a_message_that_is_not_an_object_is_invalid(self, client):
        response = client.post(ENDPOINT, json="hello")
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32600

    def test_a_foreign_origin_is_forbidden(self, client):
        """The transport requires the Origin check against DNS rebinding;
        the CSRF middleware is what does it."""
        response = client.post(
            ENDPOINT,
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Origin": "https://evil.example"},
        )
        assert response.status_code == 403

    async def test_handle_message_defaults_to_the_module_app(self):
        status, body = await mcp_http.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        )
        assert status == 200 and body["result"] == {}


# ── Auth ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def guarded(monkeypatch):
    """Auth on, flipped after the app is built (which skips the start-up OIDC
    completeness check). The environment variable, not settings: it wins over
    settings, and another module leaves it set."""
    with TestClient(create_app()) as test_client:
        monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
        yield test_client


def oauth_token(resource: str = "http://testserver/mcp", sub: str = "op-1") -> str:
    from spark_pulse import oauth_store

    return oauth_store.issue_tokens(
        client_id="sp-test",
        scope="mcp",
        resource=resource,
        user={"sub": sub, "email": f"{sub}@example.test"},
    )["access_token"]


class TestAuth:
    def test_an_oauth_token_gets_past_auth_and_the_tools_work(self, guarded):
        """The inner REST call carries the internal token, never the caller's."""
        response = modern(
            guarded,
            "tools/call",
            {"name": "list_deployments", "arguments": {}},
            name="list_deployments",
            headers={"Authorization": f"Bearer {oauth_token()}"},
        )
        assert response.status_code == 200
        assert response.json()["result"]["isError"] is False

    def test_a_wrong_token_is_401_with_a_challenge(self, guarded):
        response = modern(
            guarded, "tools/list", headers={"Authorization": "Bearer wrong"}
        )
        assert response.status_code == 401
        assert 'error="invalid_token"' in response.headers["www-authenticate"]

    def test_a_token_for_another_resource_is_refused(self, guarded):
        token = oauth_token("https://elsewhere.example/mcp")
        response = modern(
            guarded, "tools/list", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401

    def test_no_credential_is_401_naming_the_metadata(self, guarded):
        response = modern(guarded, "tools/list")
        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["www-authenticate"]

    def test_the_session_cookie_does_not_open_mcp(self, guarded):
        """OAuth only: the UI reads the catalogue from /api/mcp/tools."""
        import time

        from spark_pulse import sessions

        guarded.cookies.set(
            "token", sessions.create(expires_at=time.time() + 60, user={"sub": "x"})
        )
        assert modern(guarded, "tools/list").status_code == 401

    def test_a_signed_in_browser_opening_mcp_gets_the_app(
        self, guarded, monkeypatch, tmp_path
    ):
        """With sign-in on, a bookmark of /mcp is a page visit, not an MCP
        call: it takes the session like any other page."""
        import time

        from spark_pulse import app as app_module, sessions

        index = tmp_path / "index.html"
        index.write_text("<!doctype html><title>Spark Pulse</title>")
        monkeypatch.setattr(app_module, "_UI_DIR", tmp_path)
        monkeypatch.setattr(app_module, "_INDEX_FILE", index)
        guarded.cookies.set(
            "token", sessions.create(expires_at=time.time() + 60, user={"sub": "x"})
        )
        response = guarded.get(ENDPOINT, headers={"Accept": "text/html"})
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        # An MCP client's GET is still the MCP answer.
        guarded.cookies.clear()
        assert guarded.get(ENDPOINT).status_code == 401

    def test_the_token_opens_only_the_mcp_endpoint(self, guarded):
        response = guarded.get(
            "/api/deployments", headers={"Authorization": f"Bearer {oauth_token()}"}
        )
        assert response.status_code == 401

    def test_the_internal_header_needs_the_processes_own_value(self, guarded):
        refused = guarded.get(
            "/api/deployments", headers={mcp_auth.INTERNAL_HEADER: "guess"}
        )
        allowed = guarded.get("/api/deployments", headers=mcp_auth.internal_headers())
        assert refused.status_code == 401
        assert allowed.status_code == 200

    def test_a_principal_header_counts_only_beside_the_internal_token(self, guarded):
        forged = guarded.get(
            "/api/deployments",
            headers={mcp_auth.PRINCIPAL_HEADER: '{"sub": "admin"}'},
        )
        assert forged.status_code == 401

    def test_helpers(self):
        assert mcp_auth.is_internal(None) is False
        assert mcp_auth.internal_principal(None) == mcp_auth.MCP_PRINCIPAL
        headers = mcp_auth.internal_headers({"sub": "op-1"})
        assert mcp_auth.internal_principal(headers) == {"sub": "op-1"}
        broken = {mcp_auth.PRINCIPAL_HEADER: "not json"}
        assert mcp_auth.internal_principal(broken) == mcp_auth.MCP_PRINCIPAL
        assert mcp_auth.subject(None) == "anonymous"
        assert mcp_auth.subject({"sub": "op-1"}) == "op-1"
        assert mcp_auth.mcp_path() == "/" + config.mcp_path.strip("/")


class TestCatalogueForTheUi:
    def test_the_settings_page_reads_the_same_definitions(self, client):
        listed = client.get("/api/mcp/tools").json()["tools"]
        assert listed == [tool.definition() for tool in TOOLS]

    def test_it_is_the_session_that_opens_it_not_a_bearer(self, guarded):
        assert guarded.get("/api/mcp/tools").status_code == 401


class TestPathArguments:
    """A path argument cannot steer the in-process request to another route:
    httpx collapses dot segments and the ASGI transport decodes %2F, so
    ``../../oauth/grants/x`` would otherwise reach a route MCP leaves out."""

    @pytest.mark.parametrize(
        "tool,args",
        [
            ("delete_custom_recipe", {"recipe_id": "../../oauth/grants/sp-abc"}),
            ("get_recipe", {"recipe_id": "bundled/../../../oauth/grants"}),
            ("get_recipe", {"recipe_id": "."}),
            ("get_recipe", {"recipe_id": "a%2F..%2Fb"}),
            ("get_recipe", {"recipe_id": "a\\..\\b"}),
            ("get_deployment", {"id": "../oauth"}),
            ("get_deployment", {"id": ".."}),
        ],
    )
    def test_it_is_refused_before_any_request(self, tool, args):
        problem = validate_arguments(TOOLS_BY_NAME[tool], dict(args))
        assert problem and tool and "cannot contain" in problem

    def test_the_call_says_so_and_nothing_runs(self, client, monkeypatch):
        async def never(*args, **kwargs):
            raise AssertionError("no request may be made")

        monkeypatch.setattr(mcp_http, "_rest", never)
        result = call(
            client, "delete_custom_recipe", {"recipe_id": "../../oauth/grants/x"}
        )
        assert result["isError"] is True
        assert "Invalid arguments" in result["content"][0]["text"]

    def test_a_recipe_id_with_a_slash_still_works(self):
        assert (
            validate_arguments(
                TOOLS_BY_NAME["get_recipe"], {"recipe_id": "bundled/qwen3.8-27b"}
            )
            is None
        )
        assert (
            validate_arguments(TOOLS_BY_NAME["get_recipe"], {"recipe_id": "oci-v1..2"})
            is None
        )


class TestIntegers:
    def test_an_integral_float_is_sent_as_an_integer(self):
        tool = TOOLS_BY_NAME["kill_gpu_process"]
        args = {"pid": 1234.0, "node": "a"}
        assert validate_arguments(tool, args) is None
        assert args["pid"] == 1234 and isinstance(args["pid"], int)
        _method, path, _query, _body = tool.request(args)
        assert path.endswith("/1234")

    def test_a_fraction_is_not_an_integer(self):
        problem = validate_arguments(
            TOOLS_BY_NAME["kill_gpu_process"], {"pid": 1.5, "node": "a"}
        )
        assert problem == "pid must be an integer"


class TestCallsThatTimeOutInside:
    async def test_a_timeout_raised_by_the_app_is_its_failure_not_a_hang(
        self, monkeypatch
    ):
        """wait_for(shield(task)) re-raises a finished task's TimeoutError at
        once; treating that as the wait's own would spin without yielding
        until the budget ran out, then report the call as still running."""

        async def times_out(app, tool, args, principal=None):
            raise asyncio.TimeoutError("agent did not answer")

        monkeypatch.setattr(mcp_http, "_rest", times_out)
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        background = asyncio.ensure_future(ticker())
        try:
            result = await asyncio.wait_for(
                mcp_http.call_tool(None, "get_config", {}, version=MODERN), 2
            )
        finally:
            background.cancel()
        assert result["isError"] is True
        assert "timed out inside the app" in result["content"][0]["text"]
        assert "still running" not in result["content"][0]["text"]


class TestThroughAStandby:
    """``/mcp`` on a standby is the leader's ``/mcp`` (#285)."""

    @pytest.fixture
    def pair(self, tmp_path, monkeypatch):
        from spark_pulse import cluster
        from standby_fixtures import standby_of

        # Only the key, not HA mode: these apps are real but run without a lease.
        monkeypatch.setattr(cluster, "cluster_key", lambda: b"k" * 32)
        leader_app = create_app()
        standby_app, _http = standby_of(leader_app)
        with TestClient(leader_app) as leader, TestClient(standby_app) as standby:
            yield leader, standby

    def test_the_catalogue_is_the_same(self, pair):
        leader, standby = pair

        def names(c):
            return [
                t["name"] for t in modern(c, "tools/list").json()["result"]["tools"]
            ]

        assert names(standby) == names(leader) == [t.name for t in TOOLS]

    def test_a_tool_call_answers_alike(self, pair):
        leader, standby = pair
        assert call(standby, "list_nodes") == call(leader, "list_nodes")

    def test_the_protocol_checks_still_run_on_the_leader(self, pair):
        _leader, standby = pair
        response = modern(standby, "tools/list", headers={"Mcp-Method": "tools/call"})
        assert response.json()["error"]["code"] == -32020
