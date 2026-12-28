"""The simulated model behind the assistant: picks tools by keyword, else echoes.

It stands in for a model that can call tools, so the whole path (tool steps, an
approval, a declined one, an answer in Markdown with links) can be seen without
a GPU. It answers only from the tool results in the conversation, the way a real
one should, and repeats what it was told when it knows no better.
"""

from __future__ import annotations

import json
import re
from typing import Any


class Reply:
    """What the model says next: words, or tools to call."""

    def __init__(
        self, text: str = "", calls: list[tuple[str, dict]] | None = None, think=""
    ) -> None:
        self.text = text
        self.calls = calls or []
        self.think = think


def _turn(messages: list[dict]) -> tuple[str, dict[str, Any]]:
    """The operator's last words, and what each tool answered since."""
    asked = ""
    results: dict[str, Any] = {}
    names: dict[str, str] = {}
    for message in messages:
        if message.get("role") == "user":
            asked, results = str(message.get("content") or ""), {}
        for call in message.get("tool_calls") or []:
            names[call["id"]] = call["function"]["name"]
        if message.get("role") == "tool":
            text = str(message.get("content") or "")
            try:
                value: Any = json.loads(text)
            except ValueError:
                value = text
            results[names.get(message.get("tool_call_id") or "", "")] = value
    return asked, results


def _rows(value: Any) -> list[dict]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _run_link(run: dict) -> str:
    return f"[{run.get('name') or run.get('id')}](/jobs/{run.get('id')})"


def _gb(gb: Any) -> str:
    return f"{float(gb):.0f} GB" if isinstance(gb, (int, float)) else "unknown"


def _named(rows: list[dict], asked: str, *keys: str) -> dict | None:
    """The row the words name: the one that shares the most of them."""
    words = [w for w in re.findall(r"[a-z0-9.\-]+", asked.lower()) if len(w) > 2]
    best, most = None, (0, 0)
    for row in rows:
        first = str(row.get(keys[0]) or "").lower()
        hay = " ".join(str(row.get(k) or "") for k in keys).lower()
        # The first key is the name a person reads, so it settles a tie.
        score = (sum(w in hay for w in words), sum(w in first for w in words))
        if score > most:
            best, most = row, score
    return best


def _failed(asked: str, seen: dict, page: str) -> Reply:
    if "list_deployments" not in seen:
        return Reply(
            calls=[("list_deployments", {})], think="Find the run that failed."
        )
    runs = _rows(seen["list_deployments"])
    run = next((r for r in runs if r.get("id") and str(r["id"]) in page), None)
    run = run or next((r for r in runs if r.get("phase") == "error"), None)
    if run is None:
        return Reply("No run has failed. Everything on the list is running or stopped.")
    if "get_deployment_events" not in seen:
        return Reply(
            calls=[
                ("get_deployment_events", {"id": run["id"], "limit": 20}),
                ("get_deployment_logs", {"id": run["id"], "lines": 80}),
            ],
            think="Its events and its log say why.",
        )
    if run.get("phase") != "error":
        return Reply(f"{_run_link(run)} has not failed: it is **{run.get('phase')}**.")
    return Reply(
        f"{_run_link(run)} **ran out of memory while it loaded**.\n\n"
        f"> {run.get('error_message')}\n\n"
        "The weights needed more than the GPU had free.\n\n"
        "**What to do**\n\n"
        "1. Start it again with a lower share, for example:\n\n"
        "```yaml\ngpu_memory_utilization: 0.4\nmax_model_len: 32768\n```\n\n"
        "2. Or stop the other run on that node first.\n\n"
        "Say *start it with 0.4* and I will prepare it."
    )


def _what_runs(seen: dict) -> Reply:
    if "list_deployments" not in seen:
        return Reply(calls=[("list_deployments", {})], think="List the runs.")
    runs = _rows(seen["list_deployments"])
    live = [r for r in runs if r.get("phase") not in ("stopped", "error")]
    failed = [r for r in runs if r.get("phase") == "error"]
    if not live:
        return Reply("Nothing is running.")
    lines = ["| Run | State | Port |", "| --- | --- | --- |"]
    lines += [f"| {_run_link(r)} | {r.get('phase')} | {r.get('port')} |" for r in live]
    count = f"**{len(live)}** running" if len(live) > 1 else "**One** running"
    text = f"{count}:\n\n" + "\n".join(lines)
    if failed:
        text += f"\n\n{_run_link(failed[0])} failed. Ask me why."
    return Reply(text)


def _memory(seen: dict) -> Reply:
    if "get_memory" not in seen:
        return Reply(calls=[("get_memory", {})], think="Read the memory of each node.")
    nodes = _rows((seen["get_memory"] or {}).get("nodes"))
    lines = ["| Node | Free | Total | GPU |", "| --- | --- | --- | --- |"]
    for node in nodes:
        memory = node.get("memory_gb") or {}
        link = f"[{node.get('name')}](/cluster/{node.get('id')})"
        gpu = node.get("gpu") or [{}]
        heat = gpu[0].get("temperature")
        lines.append(
            f"| {link} | {_gb(memory.get('available'))} | {_gb(memory.get('total'))} "
            f"| {f'{heat:.0f} °C' if isinstance(heat, (int, float)) else 'unknown'} |"
        )
    free = [n for n in nodes if (n.get("memory_gb") or {}).get("available") is not None]
    best = max(free, key=lambda n: n["memory_gb"]["available"], default=None)
    text = "\n".join(lines)
    if best:
        text += f"\n\n**{best['name']}** has the most room."
    return Reply(text)


def _stop(asked: str, seen: dict, page: str) -> Reply:
    if "list_deployments" not in seen:
        return Reply(calls=[("list_deployments", {})], think="Find the run to stop.")
    live = [
        r
        for r in _rows(seen["list_deployments"])
        if r.get("phase") not in ("stopped", "error")
    ]
    run = next((r for r in live if str(r.get("id")) in page), None)
    run = _named(live, asked, "name", "model") or run
    if run is None:
        names = "\n".join(f"- {_run_link(r)}" for r in live)
        return Reply(f"Which run? These are up:\n\n{names}")
    if "stop_deployment" not in seen:
        return Reply(calls=[("stop_deployment", {"id": run["id"]})])
    answer = seen["stop_deployment"]
    if isinstance(answer, str) and "declined" in answer:
        return Reply(f"All right, {_run_link(run)} stays up.")
    return Reply(f"{_run_link(run)} is stopping. Its record stays on **Runs**.")


def _start(asked: str, seen: dict) -> Reply:
    if "list_recipes" not in seen:
        return Reply(calls=[("list_recipes", {})], think="Find the recipe.")
    recipes = _rows(seen["list_recipes"])
    recipe = _named(recipes, asked, "id", "name", "model")
    if recipe is None:
        names = "\n".join(f"- [{r['id']}](/recipes/{r['id']})" for r in recipes[:8])
        return Reply(f"Which one? These recipes are here:\n\n{names}")
    args: dict[str, Any] = {"recipe_id": recipe["id"], "allow_missing_model": True}
    share = re.search(r"\b0\.\d+\b", asked)
    if share:
        args["params"] = {"gpu_memory_utilization": float(share.group())}
    link = f"[{recipe['id']}](/recipes/{recipe['id']})"
    if "run_preflight" not in seen:
        return Reply(calls=[("run_preflight", args)], think="Check it first.")
    check = seen["run_preflight"]
    refused = isinstance(check, dict) and int(check.get("status") or 0) >= 400
    if refused or (isinstance(check, dict) and check.get("verdict") == "blocked"):
        why = check.get("detail") or "the pre-flight blocks it"
        why = why if isinstance(why, str) else json.dumps(why)
        return Reply(
            f"{link} cannot start now:\n\n> {why}\n\nStop a run to make room, or "
            "give it a smaller share of the GPU, for example *start it with 0.4*."
        )
    if "create_deployment" not in seen:
        return Reply(calls=[("create_deployment", args)])
    answer = seen["create_deployment"]
    if isinstance(answer, str) and "declined" in answer:
        return Reply("All right, nothing was started.")
    if isinstance(answer, dict) and answer.get("id"):
        said = check.get("summary") if isinstance(check, dict) else None
        text = f"{_run_link(answer)} is starting."
        return Reply(f"{text} The check before it: {said}." if said else text)
    return Reply(f"It was refused:\n\n> {json.dumps(answer)[:600]}")


def _tidy(asked: str, seen: dict, page: str) -> Reply:
    if "find_tools" not in seen:
        return Reply(
            calls=[("find_tools", {"query": "tidy node memory"}), ("list_nodes", {})],
            think="There may be a tool for that.",
        )
    nodes = _rows(seen.get("list_nodes"))
    node = next((n for n in nodes if str(n.get("id")) in page), None)
    node = _named(nodes, asked, "name") or node or (nodes[0] if nodes else None)
    if node is None:
        return Reply("There is no node to tidy.")
    if "tidy_node_memory" not in seen:
        return Reply(calls=[("tidy_node_memory", {"node_id": node["id"]})])
    answer = seen["tidy_node_memory"]
    if isinstance(answer, str) and "declined" in answer:
        return Reply("All right, the memory stays as it is.")
    return Reply(f"The memory of [{node['name']}](/cluster/{node['id']}) was tidied.")


def _remember(asked: str, seen: dict) -> Reply:
    if "remember" not in seen:
        fact = re.sub(r"(?i)^.*?\bremember\b( that)?[\s:,]*", "", asked).strip()
        return Reply(calls=[("remember", {"text": fact or asked})])
    kept = seen["remember"]
    if isinstance(kept, dict):
        return Reply("Noted. I will keep that in mind in later conversations.")
    return Reply(f"I could not keep that: {kept}.")


def _recall(system: str) -> Reply:
    kept = re.findall(r"(?m)^- \([0-9a-f]+\) (.+)$", system)
    if not kept:
        return Reply("You have not asked me to keep anything in mind yet.")
    return Reply("You told me:\n\n" + "\n".join(f"- {one}" for one in kept))


def reply(messages: list[dict]) -> Reply:
    asked, seen = _turn(messages)
    system = str(messages[0].get("content") or "") if messages else ""
    page = system.rsplit("The operator is looking at ", 1)[-1] if system else ""
    words = asked.lower()
    if re.search(r"\bwhat\b.*\b(remember|know about me|in mind)\b", words):
        return _recall(system)
    if re.search(r"\bremember\b", words):
        return _remember(asked, seen)
    if re.search(r"\b(tidy|compact)", words):
        return _tidy(asked, seen, page)
    if re.search(r"\b(why|fail\w*|broke\w*|wrong|error)\b", words):
        return _failed(asked, seen, page)
    if re.search(r"\bstop\b", words):
        return _stop(asked, seen, page)
    if re.search(r"\b(start|deploy|launch)\b", words):
        return _start(asked, seen)
    if re.search(r"\b(memory|room|free|fit|hot|nodes?)\b", words):
        return _memory(seen)
    if re.search(r"\b(running|runs?|up|happening)\b", words):
        return _what_runs(seen)
    return Reply(
        f"You said: *{asked[:300]}*\n\n"
        "I am a **simulated** model, so I only repeat what I do not recognise. Try:\n\n"
        "- What is running?\n- Why did the last run fail?\n"
        "- How much memory is free?\n- Stop gemma\n- Tidy the memory of spark-02\n"
        "- Remember that I prefer small models"
    )
