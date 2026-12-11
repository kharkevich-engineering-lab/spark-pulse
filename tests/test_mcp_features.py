"""The optional parts of MCP 2026-07-28 this server offers.

Resources and their templates, prompts, completion, confirmation of a
destructive tool through Multi Round-Trip Requests, progress on a streamed
call, ``subscriptions/listen`` and the Tasks extension — each through the real
endpoint in simulation mode, with ``_rest`` stood in only where the test is
about what the server does with an answer rather than the answer itself.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from spark_pulse import (
    mcp_confirm,
    mcp_http,
    mcp_listen,
    mcp_prompts,
    mcp_resources,
    mcp_tasks,
)
from spark_pulse.app import create_app
from spark_pulse.mcp_tools import TOOLS_BY_NAME

MODERN = "2026-07-28"
ENDPOINT = f"/{mcp_http.MCP_PATH}"
TASKS = {"extensions": {mcp_tasks.EXTENSION: {}}}
FORM = {"elicitation": {}}


@pytest.fixture
def client():
    mcp_tasks.clear()
    with TestClient(create_app()) as test_client:
        yield test_client
    mcp_tasks.clear()


def send(client, method, params=None, *, caps=None, name=None, meta=None, req_id=7):
    params = dict(params or {})
    params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": caps or {},
        **(meta or {}),
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": method,
    }
    if name is not None:
        headers["Mcp-Name"] = name
    return client.post(
        ENDPOINT,
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
        headers=headers,
    )


def result_of(response):
    assert response.status_code == 200, response.text
    return response.json()["result"]


def events(response) -> list[dict]:
    assert response.headers["content-type"].startswith("text/event-stream")
    return [
        json.loads(line[5:])
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]


def fake_rest(answers):
    """A ``_rest`` that answers each tool from ``answers``: a value, or a
    callable taking the arguments, or a list consumed one reading at a time."""
    seen: list = []

    async def rest(app, tool, args, principal=None):
        seen.append((tool.name, args, principal))
        answer = answers[tool.name]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if callable(answer):
            answer = answer(args)
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return httpx.Response(status, json=body)

    rest.seen = seen
    return rest


# ── Resources ────────────────────────────────────────────────────────────────


class TestResources:
    def test_every_resource_is_read_by_a_read_only_tool(self):
        for resource in mcp_resources.ALL:
            tool = TOOLS_BY_NAME[resource.tool]
            assert tool.read_only, resource.uri
            for variable, argument in resource.args.items():
                assert variable in resource.variables()
                assert argument in tool.properties, (resource.uri, argument)
            assert resource.uri.startswith(mcp_resources.SCHEME)

    def test_the_list_and_the_templates(self, client):
        listed = result_of(send(client, "resources/list"))
        uris = {r["uri"] for r in listed["resources"]}
        assert "spark-pulse://runs" in uris
        assert all(r["mimeType"] == "application/json" for r in listed["resources"])
        templates = result_of(send(client, "resources/templates/list"))
        assert "spark-pulse://runs/{id}/logs" in {
            t["uriTemplate"] for t in templates["resourceTemplates"]
        }

    def test_reading_one_is_its_tool_answer(self, client):
        result = result_of(
            send(
                client,
                "resources/read",
                {"uri": "spark-pulse://recipes"},
                name="spark-pulse://recipes",
            )
        )
        [content] = result["contents"]
        assert content["uri"] == "spark-pulse://recipes"
        assert content["mimeType"] == "application/json"
        assert isinstance(json.loads(content["text"]), (list, dict))
        assert result["cacheScope"] == "private" and result["ttlMs"] >= 0

    def test_a_template_with_an_id_that_has_a_slash(self, client):
        recipes = json.loads(
            result_of(
                send(
                    client,
                    "resources/read",
                    {"uri": "spark-pulse://recipes"},
                    name="spark-pulse://recipes",
                )
            )["contents"][0]["text"]
        )
        recipe_id = next(r["id"] for r in recipes if "/" in r["id"])
        uri = mcp_resources.uri_for(
            "spark-pulse://recipes/{recipe_id}", recipe_id=recipe_id
        )
        assert "%2F" in uri
        result = result_of(send(client, "resources/read", {"uri": uri}, name=uri))
        assert json.loads(result["contents"][0]["text"])["id"] == recipe_id

    @pytest.mark.parametrize(
        "uri",
        ["spark-pulse://nope", "file:///etc/passwd", "spark-pulse://runs/missing"],
    )
    def test_an_unknown_resource_is_not_found(self, client, uri):
        response = send(client, "resources/read", {"uri": uri}, name=uri)
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == -32602 and error["data"]["uri"] == uri

    def test_a_refusal_that_is_not_404_is_an_internal_error(self, client, monkeypatch):
        monkeypatch.setattr(
            mcp_http, "_rest", fake_rest({"list_nodes": (503, {"detail": "down"})})
        )
        uri = "spark-pulse://nodes"
        response = send(client, "resources/read", {"uri": uri}, name=uri)
        assert response.json()["error"]["data"]["detail"] == "down"

    def test_a_legacy_client_reads_without_cache_hints(self, client):
        response = client.post(
            ENDPOINT,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "resources/read",
                "params": {"uri": "spark-pulse://engines"},
            },
            headers={"MCP-Protocol-Version": "2025-11-25"},
        )
        result = response.json()["result"]
        assert result["contents"] and "ttlMs" not in result

    def test_the_mcp_name_header_must_be_the_uri(self, client):
        response = send(
            client, "resources/read", {"uri": "spark-pulse://runs"}, name="other"
        )
        assert response.json()["error"]["code"] == -32020

    def test_matching(self):
        template = mcp_resources.resolve("spark-pulse://runs/abc/logs")
        assert template is not None and template[1] == {"id": "abc"}
        assert mcp_resources.resolve(42) is None
        assert mcp_resources.resolve("spark-pulse://runs/a/b/logs") is None


# ── Prompts ──────────────────────────────────────────────────────────────────


class TestPrompts:
    def test_they_are_listed_with_their_arguments(self, client):
        prompts = result_of(send(client, "prompts/list"))["prompts"]
        by_name = {p["name"]: p for p in prompts}
        assert set(by_name) == set(mcp_prompts.PROMPTS_BY_NAME)
        diagnose = by_name["diagnose_run"]
        assert diagnose["arguments"][0] == {
            "name": "run",
            "description": diagnose["arguments"][0]["description"],
            "required": True,
        }

    def test_a_prompt_without_a_resource(self, client):
        result = result_of(
            send(
                client,
                "prompts/get",
                {"name": "deploy_recipe", "arguments": {"recipe": "bundled/x"}},
                name="deploy_recipe",
            )
        )
        [message] = result["messages"]
        assert message["role"] == "user"
        assert "bundled/x" in message["content"]["text"]

    def test_a_prompt_embeds_the_run_it_is_about(self, client, monkeypatch):
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest({"get_deployment": {"id": "r1", "phase": "error"}}),
        )
        result = result_of(
            send(
                client,
                "prompts/get",
                {"name": "diagnose_run", "arguments": {"run": "r1"}},
                name="diagnose_run",
            )
        )
        embedded, text = result["messages"]
        assert embedded["content"]["type"] == "resource"
        assert embedded["content"]["resource"]["uri"] == "spark-pulse://runs/r1"
        assert "r1" in text["content"]["text"]

    def test_a_prompt_about_a_run_that_does_not_exist(self, client):
        response = send(
            client,
            "prompts/get",
            {"name": "diagnose_run", "arguments": {"run": "nope"}},
            name="diagnose_run",
        )
        assert response.json()["error"]["code"] == -32602
        assert "cannot read" in response.json()["error"]["message"]

    @pytest.mark.parametrize(
        "params,message",
        [
            ({"name": "nope"}, "Unknown prompt"),
            ({"name": "diagnose_run"}, "Missing required arguments: run"),
            ({"name": "diagnose_run", "arguments": {"run": 3}}, "must be strings"),
        ],
    )
    def test_refusals(self, client, params, message):
        response = send(client, "prompts/get", params, name=params["name"])
        assert response.status_code == 400
        assert message in response.json()["error"]["message"]


# ── Completion ───────────────────────────────────────────────────────────────


class TestCompletion:
    def test_a_prompt_argument_is_completed_from_the_recipes(self, client):
        result = result_of(
            send(
                client,
                "completion/complete",
                {
                    "ref": {"type": "ref/prompt", "name": "deploy_recipe"},
                    "argument": {"name": "recipe", "value": "bundled/"},
                },
            )
        )
        completion = result["completion"]
        assert completion["values"]
        assert all(v.startswith("bundled/") for v in completion["values"])
        assert completion["total"] >= len(completion["values"])

    def test_a_template_variable_is_completed(self, client, monkeypatch):
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {"list_deployments": lambda args: [{"id": "abc"}, {"id": "xyz"}]}
            ),
        )
        result = result_of(
            send(
                client,
                "completion/complete",
                {
                    "ref": {"type": "ref/resource", "uri": "spark-pulse://runs/{id}"},
                    "argument": {"name": "id", "value": "x"},
                },
            )
        )
        assert result["completion"]["values"][0] == "xyz"

    def test_a_variable_with_no_source_completes_to_nothing(self, client):
        result = result_of(
            send(
                client,
                "completion/complete",
                {
                    "ref": {"type": "ref/prompt", "name": "deploy_recipe"},
                    "argument": {"name": "nodes", "value": ""},
                },
            )
        )
        assert "values" in result["completion"]

    def test_a_failing_source_completes_to_nothing(self, client, monkeypatch):
        monkeypatch.setattr(
            mcp_http, "_rest", fake_rest({"list_recipes": (500, {"detail": "x"})})
        )
        result = result_of(
            send(
                client,
                "completion/complete",
                {
                    "ref": {"type": "ref/prompt", "name": "deploy_recipe"},
                    "argument": {"name": "recipe", "value": ""},
                },
            )
        )
        assert result["completion"]["values"] == []

    @pytest.mark.parametrize(
        "params",
        [
            {
                "ref": {"type": "ref/prompt", "name": "nope"},
                "argument": {"name": "a", "value": ""},
            },
            {
                "ref": {"type": "ref/prompt", "name": "deploy_recipe"},
                "argument": {"name": "zz", "value": ""},
            },
            {
                "ref": {"type": "ref/resource", "uri": "spark-pulse://nope/{id}"},
                "argument": {"name": "id", "value": ""},
            },
            {"ref": {"type": "ref/other"}, "argument": {"name": "id", "value": ""}},
            {
                "ref": {"type": "ref/prompt", "name": "deploy_recipe"},
                "argument": {"value": ""},
            },
            {"ref": "x", "argument": "y"},
        ],
    )
    def test_refusals(self, client, params):
        response = send(client, "completion/complete", params)
        assert response.json()["error"]["code"] == -32602

    def test_ranking_puts_prefixes_first_and_caps_at_a_hundred(self):
        ranked = mcp_resources.rank(["b-a", "a-1", "a-2", "c"], "a")
        assert ranked["values"][:2] == ["a-1", "a-2"]
        assert "c" not in ranked["values"]
        many = mcp_resources.rank([f"x{i}" for i in range(150)], "")
        assert len(many["values"]) == 100
        assert many["total"] == 150 and many["hasMore"] is True


# ── Confirming a destructive tool ────────────────────────────────────────────


class TestConfirmation:
    ARGS = {"id": "b-1"}

    def ask(self, client, caps=FORM, args=None):
        return result_of(
            send(
                client,
                "tools/call",
                {"name": "delete_benchmark", "arguments": args or self.ARGS},
                caps=caps,
                name="delete_benchmark",
            )
        )

    def retry(self, client, state, response, args=None, caps=FORM):
        params = {
            "name": "delete_benchmark",
            "arguments": args or self.ARGS,
            "inputResponses": {"confirm": response},
        }
        if state is not None:
            params["requestState"] = state
        return send(client, "tools/call", params, caps=caps, name="delete_benchmark")

    def test_a_client_that_can_ask_is_asked_first(self, client, monkeypatch):
        rest = fake_rest({"delete_benchmark": {"deleted": "b-1"}})
        monkeypatch.setattr(mcp_http, "_rest", rest)
        asked = self.ask(client)
        assert asked["resultType"] == "input_required"
        form = asked["inputRequests"]["confirm"]
        assert form["method"] == "elicitation/create"
        assert form["params"]["mode"] == "form"
        assert "b-1" in form["params"]["message"]
        assert "ttlMs" not in asked
        assert rest.seen == []  # nothing ran

        done = result_of(
            self.retry(
                client,
                asked["requestState"],
                {"action": "accept", "content": {"confirm": True}},
            )
        )
        assert done["resultType"] == "complete" and done["isError"] is False
        assert [name for name, *_ in rest.seen] == ["delete_benchmark"]

    @pytest.mark.parametrize(
        "response,reason",
        [
            ({"action": "decline"}, "declined"),
            ({"action": "cancel"}, "dismissed"),
            ({"action": "accept", "content": {"confirm": False}}, "not confirmed"),
        ],
    )
    def test_anything_but_yes_runs_nothing(self, client, monkeypatch, response, reason):
        rest = fake_rest({"delete_benchmark": {"deleted": "b-1"}})
        monkeypatch.setattr(mcp_http, "_rest", rest)
        asked = self.ask(client)
        result = result_of(self.retry(client, asked["requestState"], response))
        assert result["isError"] is False
        assert reason in result["content"][0]["text"]
        assert rest.seen == []

    def test_a_state_is_used_once(self, client, monkeypatch):
        monkeypatch.setattr(
            mcp_http, "_rest", fake_rest({"delete_benchmark": {"deleted": "b-1"}})
        )
        state = self.ask(client)["requestState"]
        yes = {"action": "accept", "content": {"confirm": True}}
        assert result_of(self.retry(client, state, yes))["isError"] is False
        again = self.retry(client, state, yes)
        assert again.status_code == 400
        assert "already used" in again.json()["error"]["message"]

    def test_a_state_is_for_the_call_it_was_issued_for(self, client):
        state = self.ask(client)["requestState"]
        response = self.retry(
            client,
            state,
            {"action": "accept", "content": {"confirm": True}},
            args={"id": "b-2"},
        )
        assert "different call" in response.json()["error"]["message"]

    @pytest.mark.parametrize("state", [None, "garbage", "a.b", "x" * 10 + ".y"])
    def test_a_state_that_is_not_ours(self, client, state):
        response = self.retry(
            client, state, {"action": "accept", "content": {"confirm": True}}
        )
        assert response.json()["error"]["code"] == -32602

    def test_a_database_error_is_a_structured_answer_without_its_details(
        self, client, monkeypatch
    ):
        state = self.ask(client)["requestState"]

        def boom(*_a, **_k):
            raise RuntimeError("psycopg: password authentication failed for db01")

        monkeypatch.setattr(mcp_confirm, "read_state", boom)
        response = self.retry(
            client, state, {"action": "accept", "content": {"confirm": True}}
        )
        assert response.json()["error"]["code"] == -32603
        assert "db01" not in response.text and "password" not in response.text

    def test_a_database_error_recording_the_state_says_so(self, client, monkeypatch):
        state = self.ask(client)["requestState"]

        def boom(*_a, **_k):
            raise RuntimeError("connection to server at db01 refused")

        monkeypatch.setattr(mcp_confirm, "consume", boom)
        response = self.retry(
            client, state, {"action": "accept", "content": {"confirm": True}}
        )
        error = response.json()["error"]
        assert error["code"] == -32603 and "recorded" in error["message"]
        assert "db01" not in response.text

    def test_a_retry_without_an_answer_is_asked_again(self, client):
        state = self.ask(client)["requestState"]
        response = send(
            client,
            "tools/call",
            {"name": "delete_benchmark", "arguments": self.ARGS, "requestState": state},
            caps=FORM,
            name="delete_benchmark",
        )
        assert result_of(response)["resultType"] == "input_required"

    def test_a_client_that_cannot_ask_is_not_asked(self, client, monkeypatch):
        rest = fake_rest({"delete_benchmark": {"deleted": "b-1"}})
        monkeypatch.setattr(mcp_http, "_rest", rest)
        result = self.ask(client, caps={})
        assert result["resultType"] == "complete"
        assert rest.seen

    def test_a_read_only_tool_is_never_asked(self, client):
        result = result_of(
            send(
                client,
                "tools/call",
                {"name": "list_recipes", "arguments": {}},
                caps=FORM,
                name="list_recipes",
            )
        )
        assert result["resultType"] == "complete"

    def test_the_state_binds_the_caller_and_its_age(self):
        tool = TOOLS_BY_NAME["delete_benchmark"]
        asked = mcp_confirm.ask(tool, self.ARGS, subject="alice")
        with pytest.raises(mcp_confirm.StateError, match="another caller"):
            mcp_confirm.read_state(
                asked["requestState"], tool=tool, args=self.ARGS, subject="bob"
            )
        old = mcp_confirm.sign_state(
            {
                "sub": "alice",
                "tool": tool.name,
                "digest": mcp_confirm._digest(tool, self.ARGS),
                "exp": time.time() - 1,
                "nonce": "n",
            }
        )
        with pytest.raises(mcp_confirm.StateError, match="expired"):
            mcp_confirm.read_state(old, tool=tool, args=self.ARGS, subject="alice")
        forged = "e30." + asked["requestState"].split(".")[1]
        with pytest.raises(mcp_confirm.StateError):
            mcp_confirm.read_state(forged, tool=tool, args=self.ARGS, subject="alice")

    def test_used_nonces_are_swept_when_they_expire(self, monkeypatch):
        from spark_pulse import cluster, db

        monkeypatch.setattr(cluster, "ha_key", lambda: b"k" * 32)

        with db.session_scope() as session:
            session.add(mcp_confirm.UsedNonce(digest="old", expires_at=time.time() - 1))
            session.add(
                mcp_confirm.UsedNonce(digest="new", expires_at=time.time() + 60)
            )
        mcp_confirm._sweep(force=True)
        with db.session_scope() as session:
            assert session.get(mcp_confirm.UsedNonce, "old") is None
            assert session.get(mcp_confirm.UsedNonce, "new") is not None

    def test_outside_ha_a_confirmation_is_spent_in_memory_not_the_table(self):
        from spark_pulse import db

        tool = TOOLS_BY_NAME["delete_benchmark"]
        state = mcp_confirm.ask(tool, self.ARGS, subject="alice")["requestState"]
        payload = mcp_confirm.read_state(
            state, tool=tool, args=self.ARGS, subject="alice"
        )
        mcp_confirm.consume(payload)
        with pytest.raises(mcp_confirm.StateError, match="already used"):
            mcp_confirm.consume(payload)
        with db.session_scope() as session:
            assert session.query(mcp_confirm.UsedNonce).count() == 0

    def test_a_confirmation_is_spent_once_in_the_table(self, monkeypatch):
        from spark_pulse import cluster

        monkeypatch.setattr(cluster, "ha_key", lambda: b"k" * 32)
        monkeypatch.setattr(cluster, "subkey", lambda purpose, **kw: b"k" * 32)
        tool = TOOLS_BY_NAME["delete_benchmark"]
        state = mcp_confirm.ask(tool, self.ARGS, subject="alice")["requestState"]
        payload = mcp_confirm.read_state(
            state, tool=tool, args=self.ARGS, subject="alice"
        )
        mcp_confirm.consume(payload)
        with pytest.raises(mcp_confirm.StateError, match="already used"):
            mcp_confirm.consume(payload)
        with pytest.raises(mcp_confirm.StateError, match="already used"):
            mcp_confirm.read_state(state, tool=tool, args=self.ARGS, subject="alice")

    @pytest.mark.parametrize(
        "caps,expected",
        [
            ({"elicitation": {}}, True),
            ({"elicitation": {"form": {}}}, True),
            ({"elicitation": {"url": {}}}, False),
            ({"elicitation": True}, False),
            ("x", False),
            ({}, False),
        ],
    )
    def test_what_counts_as_able_to_ask(self, caps, expected):
        assert mcp_confirm.wants_form(caps) is expected

    def test_an_answer_that_is_not_an_object_is_no_answer(self):
        assert mcp_confirm.answer({"inputResponses": {"confirm": "yes"}}) is None
        assert mcp_confirm.answer({"inputResponses": []}) is None


# ── Progress ─────────────────────────────────────────────────────────────────


class TestProgress:
    def test_a_call_with_a_token_is_streamed_with_progress(self, client, monkeypatch):
        """A download is followed to its end, each reading a notification."""
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0)
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {
                    "download_model": {"id": "job-1", "status": "queued"},
                    "model_download_status": [
                        {"status": "running", "bytes_done": 1, "bytes_total": 4},
                        {
                            "status": "running",
                            "bytes_done": 2,
                            "bytes_total": 4,
                            "current_file": "a.gguf",
                        },
                        {"status": "completed", "bytes_done": 4, "bytes_total": 4},
                    ],
                }
            ),
        )
        response = send(
            client,
            "tools/call",
            {"name": "download_model", "arguments": {"model": "org/m"}},
            name="download_model",
            meta={"progressToken": "p1"},
        )
        assert response.headers["x-accel-buffering"] == "no"
        messages = events(response)
        progress = [m["params"] for m in messages if m.get("method")]
        assert {p["progressToken"] for p in progress} == {"p1"}
        values = [p["progress"] for p in progress]
        assert values == sorted(values) and len(set(values)) == len(values)
        assert any("25%" in p["message"] for p in progress)
        assert any("a.gguf" in p["message"] for p in progress)
        final = messages[-1]
        assert final["id"] == 7
        result = final["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["outcome"]["status"] == "completed"
        assert result["structuredContent"]["response"]["id"] == "job-1"

    def test_a_failed_operation_is_a_tool_error(self, client, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0)
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {
                    "pull_image": {"id": "p-1", "status": "queued"},
                    "image_pull_status": {"status": "failed", "error": "no space"},
                }
            ),
        )
        response = send(
            client,
            "tools/call",
            {"name": "pull_image", "arguments": {"ref": "x"}},
            name="pull_image",
            meta={"progressToken": 3},
        )
        final = events(response)[-1]["result"]
        assert final["isError"] is True
        assert "no space" in json.dumps(final["structuredContent"])

    def test_following_stops_at_the_budget(self, client, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0)
        tool = TOOLS_BY_NAME["create_deployment"]
        monkeypatch.setitem(
            TOOLS_BY_NAME,
            "create_deployment",
            type(tool)(**{**tool.__dict__, "timeout": 0.05}),
        )
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {
                    "create_deployment": {"id": "r1", "status": "starting"},
                    "get_deployment": {"id": "r1", "phase": "starting"},
                }
            ),
        )
        response = send(
            client,
            "tools/call",
            {"name": "create_deployment", "arguments": {"recipe_id": "x"}},
            name="create_deployment",
            meta={"progressToken": "t"},
        )
        final = events(response)[-1]["result"]["structuredContent"]
        assert "still in progress" in final["note"]

    def test_a_slow_call_sends_heartbeats(self, client, monkeypatch):
        monkeypatch.setattr(mcp_http, "HEARTBEAT_SECONDS", 0.02)

        async def slow(app, tool, args, principal=None):
            await asyncio.sleep(0.15)
            return httpx.Response(200, json={"ok": True})

        monkeypatch.setattr(mcp_http, "_rest", slow)
        response = send(
            client,
            "tools/call",
            {"name": "list_recipes", "arguments": {}},
            name="list_recipes",
            meta={"progressToken": "hb"},
        )
        messages = events(response)
        assert any("running" in m["params"]["message"] for m in messages[:-1])
        assert messages[-1]["result"]["structuredContent"] == {"ok": True}

    def test_without_a_token_the_answer_is_plain_json(self, client):
        response = send(
            client, "tools/call", {"name": "list_recipes"}, name="list_recipes"
        )
        assert response.headers["content-type"].startswith("application/json")

    def test_a_stream_turns_a_crash_into_an_error(self, client, monkeypatch):
        async def boom(call, method, params):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(mcp_http, "_dispatch", boom)
        response = send(
            client,
            "tools/call",
            {"name": "list_recipes"},
            name="list_recipes",
            meta={"progressToken": 1},
        )
        assert "kaboom" in events(response)[-1]["error"]["message"]

    def test_a_stream_carries_an_mcp_error(self, client):
        response = send(
            client,
            "tools/call",
            {"name": "no_such_tool"},
            name="no_such_tool",
            meta={"progressToken": 1},
        )
        assert events(response)[-1]["error"]["code"] == -32602

    async def test_a_quiet_stream_is_kept_alive(self, monkeypatch):
        monkeypatch.setattr(mcp_http.Stream, "KEEPALIVE_SECONDS", 0.01)
        call = mcp_http.Call(app=None, version=MODERN, modern=True)

        async def slow():
            await asyncio.sleep(0.05)
            return {}

        stream = mcp_http.Stream(call, 1, "tools/call", slow)
        got = [m async for m in stream.messages()]
        assert None in got
        assert got[-1]["result"]["resultType"] == "complete"
        assert mcp_http.sse_event(None) == b":\n\n"


# ── Tasks ────────────────────────────────────────────────────────────────────


class TestTasks:
    def start(self, client, tool="download_model", args=None):
        return result_of(
            send(
                client,
                "tools/call",
                {
                    "name": tool,
                    "arguments": {"model": "org/m"} if args is None else args,
                },
                caps=TASKS,
                name=tool,
            )
        )

    def get(self, client, task_id, caps=TASKS):
        return send(client, "tasks/get", {"taskId": task_id}, caps=caps, name=task_id)

    def wait(self, client, task_id, status):
        for _ in range(200):
            task = result_of(self.get(client, task_id))
            if task["status"] == status:
                return task
            time.sleep(0.01)
        raise AssertionError(f"task never reached {status}: {task}")

    def test_a_long_call_is_a_task_that_ends_with_the_outcome(
        self, client, monkeypatch
    ):
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0)
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {
                    "download_model": {"id": "job-1", "status": "queued"},
                    "model_download_status": [
                        {"status": "running", "bytes_done": 1, "bytes_total": 2},
                        {"status": "completed", "bytes_done": 2, "bytes_total": 2},
                    ],
                }
            ),
        )
        handle = self.start(client)
        assert handle["resultType"] == "task"
        assert handle["status"] == "working"
        assert handle["ttlMs"] == mcp_tasks.TTL_MS and handle["pollIntervalMs"] > 0
        assert len(handle["taskId"]) >= 24
        done = self.wait(client, handle["taskId"], "completed")
        assert done["resultType"] == "complete"
        assert done["result"]["structuredContent"]["outcome"]["status"] == "completed"
        assert "statusMessage" not in done

    def test_a_refused_start_completes_as_a_tool_error(self, client, monkeypatch):
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest({"download_model": (409, {"detail": "already running"})}),
        )
        done = self.wait(client, self.start(client)["taskId"], "completed")
        assert done["result"]["isError"] is True
        assert "already running" in done["result"]["content"][0]["text"]

    def test_a_long_call_with_nothing_to_follow_is_a_task_too(
        self, client, monkeypatch
    ):
        monkeypatch.setattr(mcp_http, "_rest", fake_rest({"list_cache": {"nodes": []}}))
        handle = self.start(client, "list_cache", {})
        done = self.wait(client, handle["taskId"], "completed")
        assert done["result"]["structuredContent"] == {"nodes": []}

    def test_a_crash_is_a_failed_task(self, client, monkeypatch):
        async def boom(app, tool, args, principal=None):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(mcp_http, "_rest", boom)
        failed = self.wait(
            client, self.start(client, "list_cache", {})["taskId"], "failed"
        )
        assert failed["error"]["code"] == -32603

    def test_a_short_call_is_not_a_task(self, client):
        result = result_of(
            send(
                client,
                "tools/call",
                {"name": "list_recipes"},
                caps=TASKS,
                name="list_recipes",
            )
        )
        assert result["resultType"] == "complete"

    def test_cancelling_stops_following(self, client, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0.01)
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {
                    "download_model": {"id": "job-1", "status": "queued"},
                    "model_download_status": {"status": "running"},
                }
            ),
        )
        task_id = self.start(client)["taskId"]
        ack = send(
            client, "tasks/cancel", {"taskId": task_id}, caps=TASKS, name=task_id
        )
        assert result_of(ack)["resultType"] == "complete"
        cancelled = result_of(self.get(client, task_id))
        assert cancelled["status"] == "cancelled"
        assert "not undone" in cancelled["statusMessage"]
        # Cancelling a finished task changes nothing.
        send(client, "tasks/cancel", {"taskId": task_id}, caps=TASKS, name=task_id)
        assert result_of(self.get(client, task_id))["status"] == "cancelled"

    def test_an_update_is_acknowledged(self, client, monkeypatch):
        monkeypatch.setattr(mcp_http, "_rest", fake_rest({"list_cache": {}}))
        task_id = self.start(client, "list_cache", {})["taskId"]
        response = send(
            client,
            "tasks/update",
            {"taskId": task_id, "inputResponses": {"x": {}}},
            caps=TASKS,
            name=task_id,
        )
        assert result_of(response) == {
            "resultType": "complete",
            "_meta": result_of(response)["_meta"],
        }

    def test_an_unknown_task(self, client):
        response = self.get(client, "nope")
        assert response.json()["error"]["code"] == -32602

    def test_another_callers_task_does_not_exist_for_you(self, client, monkeypatch):
        monkeypatch.setattr(mcp_http, "_rest", fake_rest({"list_cache": {}}))
        task_id = self.start(client, "list_cache", {})["taskId"]
        assert mcp_tasks.load(task_id, "anonymous") is not None
        assert mcp_tasks.load(task_id, "someone-else") is None

    def test_tasks_need_the_extension(self, client):
        response = self.get(client, "x", caps={})
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == -32021
        assert (
            mcp_tasks.EXTENSION in error["data"]["requiredCapabilities"]["extensions"]
        )

    def test_the_mcp_name_header_must_be_the_task(self, client):
        response = send(client, "tasks/get", {"taskId": "a"}, caps=TASKS, name="b")
        assert response.json()["error"]["code"] == -32020

    def test_a_legacy_client_has_no_tasks(self, client):
        response = client.post(
            ENDPOINT,
            json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {}},
            headers={"MCP-Protocol-Version": "2025-11-25"},
        )
        assert response.json()["error"]["code"] == -32601

    def test_a_finished_task_is_forgotten_after_its_ttl(self):
        record = mcp_tasks.TaskRecord(task_id="t", subject="s", status="completed")
        record.finished = time.time() - mcp_tasks.TTL_MS / 1000 - 1
        mcp_tasks._insert(record)
        assert mcp_tasks.load("t", "s") is None
        assert mcp_tasks.load(5, "s") is None

    @pytest.mark.parametrize(
        "name,reading,expected",
        [
            (
                "create_deployment",
                {"phase": "error", "phase_reason": "oom"},
                "run error: oom",
            ),
            ("create_deployment", {"status": "starting"}, "run starting"),
            ("pull_image", {"status": "running", "percent": 41.6}, "pull running 42%"),
            ("run_benchmark", {"status": "running"}, "benchmark running"),
            ("download_model", {"status": "x", "bytes_total": "bad"}, "download x"),
        ],
    )
    def test_what_each_reading_says(self, name, reading, expected):
        assert mcp_tasks.FOLLOWS[name].describe(reading) == expected

    @pytest.mark.parametrize(
        "readings,expected_reads",
        [
            ([(404, {"detail": "gone"})], 1),
            ([(500, {"detail": "x"})], 3),
        ],
    )
    def test_an_operation_that_cannot_be_read_ends_the_following(
        self, monkeypatch, readings, expected_reads
    ):
        """A run deleted while queued must not leave a task working forever."""
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0)
        monkeypatch.setattr(mcp_tasks, "MAX_FAILED_READS", 3)
        spec = mcp_tasks.FOLLOWS["create_deployment"]
        reads = []

        async def read(tool, args):
            reads.append(args)
            return readings[0]

        async def report(text):
            pass

        outcome = asyncio.run(
            mcp_tasks.follow(spec, {"id": "r1"}, read=read, report=report)
        )
        assert outcome[1:] == (False, False)
        assert len(reads) == expected_reads

    def test_following_has_a_ceiling_even_without_a_deadline(self, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0)
        monkeypatch.setattr(mcp_tasks, "FOLLOW_LIMIT_SECONDS", 0)
        spec = mcp_tasks.FOLLOWS["create_deployment"]

        async def read(tool, args):
            return 200, {"phase": "starting"}

        async def report(text):
            pass

        outcome = asyncio.run(
            mcp_tasks.follow(spec, {"id": "r1"}, read=read, report=report)
        )
        assert outcome[1] is False

    def test_a_task_whose_operation_vanished_says_so(self, client, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0)
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {
                    "download_model": {"id": "job-1", "status": "queued"},
                    "model_download_status": (404, {"detail": "no such job"}),
                }
            ),
        )
        done = self.wait(client, self.start(client)["taskId"], "completed")
        assert "stopped following" in done["result"]["structuredContent"]["note"]

    def test_a_start_without_an_id_is_not_followed(self):
        spec = mcp_tasks.FOLLOWS["download_model"]

        async def never(*a):
            raise AssertionError

        outcome = asyncio.run(
            mcp_tasks.follow(spec, {"status": "queued"}, read=never, report=never)
        )
        assert outcome == (None, False, False)
        assert spec.state_of("not a dict") == ""


# ── subscriptions/listen ─────────────────────────────────────────────────────


class TestListen:
    def listen(self, client, notifications, caps=TASKS, accept=None):
        headers = {
            "Accept": accept or "application/json, text/event-stream",
            "MCP-Protocol-Version": MODERN,
            "Mcp-Method": "subscriptions/listen",
        }
        return client.post(
            ENDPOINT,
            json={
                "jsonrpc": "2.0",
                "id": "sub-1",
                "method": "subscriptions/listen",
                "params": {
                    "notifications": notifications,
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": MODERN,
                        "io.modelcontextprotocol/clientCapabilities": caps,
                    },
                },
            },
            headers=headers,
        )

    def test_a_finished_task_is_reported_and_the_stream_closes(
        self, client, monkeypatch
    ):
        monkeypatch.setattr(mcp_http, "_rest", fake_rest({"list_cache": {"nodes": []}}))
        task_id = TestTasks().start(client, "list_cache", {})["taskId"]
        TestTasks().wait(client, task_id, "completed")
        messages = events(
            self.listen(
                client,
                {
                    "taskIds": [task_id, "not-mine"],
                    "toolsListChanged": True,
                    "resourceSubscriptions": ["spark-pulse://nope"],
                },
            )
        )
        ack, note, end = messages
        assert ack["method"] == "notifications/subscriptions/acknowledged"
        assert ack["params"]["notifications"] == {"taskIds": [task_id]}
        assert ack["params"]["_meta"][mcp_listen.META_SUBSCRIPTION] == "sub-1"
        assert note["method"] == "notifications/tasks"
        assert note["params"]["taskId"] == task_id
        assert note["params"]["status"] == "completed"
        assert end["id"] == "sub-1"
        assert end["result"]["_meta"][mcp_listen.META_SUBSCRIPTION] == "sub-1"

    def test_a_task_that_finishes_while_watched_is_pushed(self, client, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FOLLOW_SECONDS", 0.05)
        monkeypatch.setattr(
            mcp_http,
            "_rest",
            fake_rest(
                {
                    "download_model": {"id": "j", "status": "queued"},
                    "model_download_status": [
                        {"status": "running"},
                        {"status": "running"},
                        {"status": "completed"},
                    ],
                }
            ),
        )
        task_id = TestTasks().start(client)["taskId"]
        messages = events(self.listen(client, {"taskIds": [task_id]}))
        statuses = [
            m["params"]["status"]
            for m in messages
            if m.get("method") == "notifications/tasks"
        ]
        assert statuses[-1] == "completed"
        assert "result" in messages[-1]

    def test_nothing_to_watch_closes_at_once(self, client):
        messages = events(self.listen(client, {"promptsListChanged": True}))
        assert messages[0]["params"]["notifications"] == {}
        assert messages[-1]["result"]["resultType"] == "complete"

    def test_task_ids_need_the_extension(self, client):
        response = self.listen(client, {"taskIds": ["x"]}, caps={})
        assert response.json()["error"]["code"] == -32021

    @pytest.mark.parametrize(
        "notifications",
        [None, {"resourceSubscriptions": "x"}, {"taskIds": "x"}],
    )
    def test_a_malformed_filter(self, client, notifications):
        response = self.listen(client, notifications)
        assert response.json()["error"]["code"] == -32602

    def test_a_listen_needs_a_stream(self, client):
        response = self.listen(client, {}, accept="application/json")
        assert response.json()["error"]["code"] == -32600

    def test_a_legacy_client_cannot_listen(self, client):
        response = client.post(
            ENDPOINT,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "subscriptions/listen",
                "params": {},
            },
            headers={"MCP-Protocol-Version": "2025-11-25"},
        )
        assert response.json()["error"]["code"] == -32601

    async def test_a_watched_resource_that_changes_is_reported(self, monkeypatch):
        monkeypatch.setattr(mcp_listen, "POLL_SECONDS", 0.01)
        readings = iter([{"a": 1}, {"a": 1}, {"a": 2}])
        sent: list = []

        async def read(uri):
            return next(readings, {"a": 2})

        async def emit(message):
            sent.append(message)
            if message["method"] == "notifications/resources/updated":
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await mcp_listen.run(
                "s",
                {"resourceSubscriptions": ["spark-pulse://runs"]},
                subject="x",
                emit=emit,
                read_resource=read,
            )
        assert sent[-1]["params"]["uri"] == "spark-pulse://runs"
        assert sent[-1]["params"]["_meta"][mcp_listen.META_SUBSCRIPTION] == "s"

    async def test_reading_a_watched_resource_that_fails_is_a_reading(self):
        call = mcp_http.Call(app=None, version=MODERN, modern=True)
        contents = await mcp_http._contents(call, "spark-pulse://nope")
        assert contents["error"] == "Resource not found"


class TestTasksInTheDatabase:
    """Task state outlives the process that started it (#286)."""

    @staticmethod
    def stored(task_id):
        from spark_pulse.db import session_scope

        with session_scope() as db:
            return db.get(mcp_tasks.McpTask, task_id)

    def test_a_task_is_a_row_with_the_term_that_owns_it(self, client, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "_term", lambda: 5)
        monkeypatch.setattr(mcp_http, "_rest", fake_rest({"list_cache": {}}))
        handle = TestTasks().start(client, "list_cache", {})
        row = self.stored(handle["taskId"])
        assert row is not None and row.term == 5 and row.subject == "anonymous"

    def test_a_task_is_found_with_no_memory_of_it(self):
        record = mcp_tasks.TaskRecord(task_id="t1", subject="s", status="completed")
        record.result = {"ok": True}
        mcp_tasks._insert(record)
        found = mcp_tasks.load("t1", "s")
        assert found is not None and found.result == {"ok": True}
        assert found.worker is None
        assert mcp_tasks.load("t1", "other") is None

    def test_a_new_term_ends_what_an_older_one_left_working(self):
        for task_id, term, status in (
            ("old", 1, "working"),
            ("older-done", 1, "completed"),
            ("same", 2, "working"),
            ("newer", 3, "working"),
        ):
            mcp_tasks._insert(
                mcp_tasks.TaskRecord(
                    task_id=task_id, subject="s", status=status, term=term
                )
            )
        assert mcp_tasks.fail_stale(2) == 1
        old = mcp_tasks.load("old", "s")
        assert old.status == "failed" and old.finished is not None
        assert mcp_tasks.RESTARTED in old.error["message"]
        assert old.wire()["error"]["code"] == -32603
        assert mcp_tasks.load("older-done", "s").status == "completed"
        assert mcp_tasks.load("same", "s").status == "working"
        assert mcp_tasks.load("newer", "s").status == "working"

    def test_a_deposed_followers_late_answer_does_not_undo_the_failure(self):
        record = mcp_tasks.TaskRecord(task_id="late", subject="s", term=1)
        mcp_tasks._insert(record)
        mcp_tasks.fail_stale(2)
        record.status, record.result = "completed", {"ok": True}
        assert mcp_tasks._save(record) is False
        assert mcp_tasks.load("late", "s").status == "failed"

    def test_a_cancel_from_another_process_is_recorded(self):
        record = mcp_tasks.TaskRecord(task_id="c", subject="s")
        mcp_tasks._insert(record)
        asyncio.run(mcp_tasks.cancel(mcp_tasks.load("c", "s")))
        assert mcp_tasks.load("c", "s").status == "cancelled"

    def test_the_sweep_runs_on_write(self):
        old = mcp_tasks.TaskRecord(task_id="gone", subject="s", status="completed")
        old.finished = time.time() - mcp_tasks.TTL_MS / 1000 - 1
        mcp_tasks._insert(old)
        mcp_tasks._sweep(force=True)
        assert self.stored("gone") is None


class TestTaskWrites:
    """The last write of a task, and who hears of it (#286 review)."""

    async def test_a_write_that_loses_to_a_failure_notifies_the_stored_state(self):
        record = mcp_tasks.TaskRecord(task_id="n", subject="s", term=1)
        mcp_tasks._insert(record)
        queue = mcp_tasks.watch("n")
        mcp_tasks.fail_stale(2)
        record.status, record.result = "completed", {"ok": True}
        await mcp_tasks._changed_async(record)
        heard = queue.get_nowait()
        assert heard["status"] == "failed"
        assert record.status == "failed" and record.result is None

    async def test_a_final_write_that_raises_once_is_retried(self, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FINAL_RETRY_SECONDS", 0)
        real = mcp_tasks._save
        calls = []

        def flaky(record):
            calls.append(record.status)
            if len(calls) == 1:
                raise RuntimeError("database went away")
            return real(record)

        monkeypatch.setattr(mcp_tasks, "_save", flaky)

        async def work(report):
            return {"ok": True}

        record = await mcp_tasks.start("s", work, message="m")
        await record.worker
        stored = mcp_tasks.load(record.task_id, "s")
        assert stored.status == "completed" and stored.result == {"ok": True}
        assert len(calls) == 2

    async def test_a_result_that_cannot_be_stored_ends_as_a_failure(self, monkeypatch):
        monkeypatch.setattr(mcp_tasks, "FINAL_RETRY_SECONDS", 0)

        class Poison(dict):
            pass

        real = mcp_tasks._save

        def refuse_the_result(record):
            if record.status == "completed":
                raise ValueError("not serialisable")
            return real(record)

        monkeypatch.setattr(mcp_tasks, "_save", refuse_the_result)

        async def work(report):
            return Poison(x=1)

        record = await mcp_tasks.start("s", work, message="m")
        await record.worker
        stored = mcp_tasks.load(record.task_id, "s")
        assert stored.status == "failed"
        assert "could not be recorded" in stored.error["message"]

    async def test_the_sweep_is_throttled_but_a_read_never_shows_an_expired_task(
        self, monkeypatch
    ):
        old = mcp_tasks.TaskRecord(task_id="e", subject="s", status="completed")
        old.finished = time.time() - mcp_tasks.TTL_MS / 1000 - 1
        mcp_tasks._insert(old)
        mcp_tasks._sweep(force=True)
        mcp_tasks._insert(
            old.__class__(
                task_id="e2", subject="s", status="completed", finished=old.finished
            )
        )
        mcp_tasks._sweep()  # throttled: this is inside the minute
        assert TestTasksInTheDatabase.stored("e2") is not None
        assert mcp_tasks.load("e2", "s") is None
        assert await mcp_tasks.get("e2", "s") is None

    async def test_a_task_followed_on_this_process_survives_its_own_new_term(self):
        """The same replica losing and regaining the lease: its follower is
        alive, so the task is re-stamped and finishes, not failed."""
        release = asyncio.Event()

        async def work(report):
            await release.wait()
            return {"ok": True}

        record = await mcp_tasks.start("s", work, message="m")
        assert mcp_tasks.fail_stale(record.term + 1) == 0
        assert mcp_tasks.load(record.task_id, "s").term == record.term + 1
        assert mcp_tasks.load(record.task_id, "s").status == "working"
        release.set()
        await record.worker
        done = mcp_tasks.load(record.task_id, "s")
        assert done.status == "completed" and done.result == {"ok": True}

    async def test_a_task_whose_follower_is_elsewhere_still_fails(self):
        mcp_tasks._insert(mcp_tasks.TaskRecord(task_id="foreign", subject="s", term=1))
        assert mcp_tasks.fail_stale(2) == 1
        assert mcp_tasks.load("foreign", "s").status == "failed"

    async def test_a_dropped_connection_is_retried_with_the_result_intact(
        self, monkeypatch
    ):
        from sqlalchemy.exc import OperationalError

        monkeypatch.setattr(mcp_tasks, "FINAL_RETRY_SECONDS", 0)
        real = mcp_tasks._save
        calls = []

        def drops_twice(record):
            calls.append(record.status)
            if len(calls) <= 2:
                raise OperationalError("UPDATE", {}, Exception("server closed"))
            return real(record)

        monkeypatch.setattr(mcp_tasks, "_save", drops_twice)

        async def work(report):
            return {"big": "result"}

        record = await mcp_tasks.start("s", work, message="m")
        await record.worker
        stored = mcp_tasks.load(record.task_id, "s")
        assert stored.status == "completed" and stored.result == {"big": "result"}
        assert set(calls) == {"completed"}

    async def test_a_write_that_never_lands_is_still_heard_by_watchers(
        self, monkeypatch
    ):
        from sqlalchemy.exc import OperationalError

        monkeypatch.setattr(mcp_tasks, "FINAL_RETRY_SECONDS", 0)

        def always_down(record):
            raise OperationalError("UPDATE", {}, Exception("down"))

        monkeypatch.setattr(mcp_tasks, "_save", always_down)

        async def work(report):
            return {"ok": True}

        record = await mcp_tasks.start("s", work, message="m")
        queue = mcp_tasks.watch(record.task_id)
        await record.worker
        heard = queue.get_nowait()
        assert heard["status"] == "completed"


class TestConfirmationAcrossReplicas:
    """In HA mode the key is the cluster's, so any replica verifies (#316)."""

    ARGS = {"id": "b-1"}

    @pytest.fixture
    def ha(self, tmp_path, monkeypatch):
        from spark_pulse import cluster

        path = cluster.generate_key_file(tmp_path / "cluster.key")
        monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
        monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
        return path

    def test_a_state_minted_under_one_process_key_is_read_under_the_cluster_key(
        self, ha, monkeypatch
    ):
        tool = TOOLS_BY_NAME["delete_benchmark"]
        state = mcp_confirm.ask(tool, self.ARGS, subject="alice")["requestState"]
        # Another process: a different per-process random key changes nothing.
        monkeypatch.setattr(mcp_confirm, "_KEY", b"\x09" * 32)
        payload = mcp_confirm.read_state(
            state, tool=tool, args=self.ARGS, subject="alice"
        )
        mcp_confirm.consume(payload)
        with pytest.raises(mcp_confirm.StateError, match="already used"):
            mcp_confirm.read_state(state, tool=tool, args=self.ARGS, subject="alice")

    def test_without_ha_each_process_has_its_own_key(self, monkeypatch):
        tool = TOOLS_BY_NAME["delete_benchmark"]
        state = mcp_confirm.ask(tool, self.ARGS, subject="alice")["requestState"]
        monkeypatch.setattr(mcp_confirm, "_KEY", b"\x09" * 32)
        with pytest.raises(mcp_confirm.StateError, match="not one this server"):
            mcp_confirm.read_state(state, tool=tool, args=self.ARGS, subject="alice")

    def test_the_environment_changing_between_the_check_and_the_read_changes_nothing(
        self, ha, monkeypatch
    ):
        # #403: the key path used to be read twice, once to decide HA and once
        # to read the key. Unset the variable at the point between the two: one
        # read decides both, so it neither crashes nor falls back.
        from spark_pulse import cluster

        expected = cluster.cluster_key()

        def postgres_then_the_environment_unwinds():
            monkeypatch.delenv(cluster.CLUSTER_KEY_FILE_ENV)
            return True

        monkeypatch.setattr(
            cluster, "postgres_configured", postgres_then_the_environment_unwinds
        )
        assert cluster.ha_key() == expected

    def test_without_a_key_path_it_is_not_ha(self, monkeypatch):
        from spark_pulse import cluster, config_store

        monkeypatch.delenv(cluster.CLUSTER_KEY_FILE_ENV, raising=False)
        monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
        assert cluster.ha_key() is None
        assert config_store.store() is config_store.FILES

    def test_the_ha_decision_is_carried_from_read_state_to_consume(
        self, ha, monkeypatch
    ):
        # #416: the key file changing between the two cannot check the nonce in
        # the table and spend it in memory (or the reverse).
        from spark_pulse import cluster, db

        tool = TOOLS_BY_NAME["delete_benchmark"]
        state = mcp_confirm.ask(tool, self.ARGS, subject="alice")["requestState"]
        payload = mcp_confirm.read_state(
            state, tool=tool, args=self.ARGS, subject="alice"
        )
        assert payload.ha is True
        monkeypatch.delenv(cluster.CLUSTER_KEY_FILE_ENV)  # not HA any more
        mcp_confirm.consume(payload)
        with db.session_scope() as session:
            assert session.query(mcp_confirm.UsedNonce).count() == 1
        assert (
            mcp_confirm._nonce_digest(payload.payload["nonce"])
            not in mcp_confirm._spent
        )

    def test_a_configured_key_file_that_is_gone_still_raises(self, ha):
        # The other half: a replica whose key vanished must stop, never write
        # to its local files.
        from spark_pulse import cluster, config_store

        ha.unlink()
        for call in (
            cluster.ha_key,
            config_store.store,
            lambda: mcp_confirm.sign_state({"exp": 1}),
        ):
            with pytest.raises(cluster.ClusterKeyError, match="cannot read"):
                call()
