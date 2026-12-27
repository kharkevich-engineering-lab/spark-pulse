"""MCP prompts: the workflows an operator asks for most, ready to send.

Each prompt is a user message that names the tools to use, in order, and
what to look at — the procedure ``INSTRUCTIONS`` describes, specialised to one
job. Where the job is about one thing (a run), the prompt embeds that thing as
a resource, read when the prompt is fetched, so the model starts from the
current state rather than from a tool call it may skip.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from spark_pulse import mcp_resources


@dataclass(frozen=True)
class Argument:
    name: str
    description: str
    required: bool = False

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "required": self.required,
        }


@dataclass(frozen=True)
class Prompt:
    name: str
    title: str
    description: str
    template: str
    arguments: tuple[Argument, ...] = ()
    #: A resource template to embed, filled from the arguments.
    embed: str | None = None
    #: Text used for an optional argument that was not given.
    defaults: dict[str, str] = field(default_factory=dict)

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "arguments": [a.definition() for a in self.arguments],
        }

    def missing(self, args: dict[str, str]) -> list[str]:
        return [a.name for a in self.arguments if a.required and not args.get(a.name)]

    def render(self, args: dict[str, str]) -> str:
        values = {a.name: args.get(a.name) or "" for a in self.arguments}
        for key, text in self.defaults.items():
            if not values.get(key):
                values[key] = text
        return self.template.format(**values)


PROMPTS: list[Prompt] = [
    Prompt(
        name="deploy_recipe",
        title="Deploy a recipe",
        description="Check that a recipe fits, plan it, pre-flight it, start it "
        "and watch it until it serves.",
        arguments=(
            Argument("recipe", "The recipe id, from list_recipes.", required=True),
            Argument(
                "nodes",
                "Node addresses to run on, head first, comma separated. "
                "Leave out for one node.",
            ),
        ),
        defaults={"nodes": "one node, whichever the plan picks"},
        template=(
            "Deploy the Spark Pulse recipe `{recipe}` on {nodes}.\n\n"
            "1. get_recipe and check `fit`: stop and tell me if it reads "
            "`wont_run`, with the reason.\n"
            "2. plan_deployment and show me the plan's warnings, the port, the "
            "memory budget per node and whether the model is present.\n"
            "3. run_preflight. If the verdict is `blocked`, stop and explain what "
            "failed. If it is `slow`, say what has to move first.\n"
            "4. create_deployment. If it is refused with `missing_model`, offer "
            "schedule_deployment instead.\n"
            "5. Watch get_deployment until `phase` is `running` or `error`. On "
            "error, read get_deployment_events and get_deployment_logs and tell "
            "me the root cause.\n"
            "Finish with the run id, the endpoint and the port."
        ),
    ),
    Prompt(
        name="diagnose_run",
        title="Diagnose a run",
        description="Explain why a run failed or is not serving, from its "
        "record, events and logs.",
        arguments=(Argument("run", "The run (deployment) id.", required=True),),
        embed=mcp_resources.SCHEME + "runs/{run}",
        template=(
            "The Spark Pulse run `{run}` is attached. Work out why it is not "
            "serving, or why it failed.\n\n"
            "Read get_deployment_events (the timeline) and get_deployment_logs "
            "(look for the *Root cause:* lines first). If memory is involved, "
            "compare with get_memory for the run's nodes. If the image or the "
            "model is involved, check get_image_presence or get_model_presence on "
            "those nodes.\n\n"
            "Tell me the root cause in one or two sentences, the evidence, and "
            "the change that would fix it. Do not stop or restart anything "
            "without asking."
        ),
    ),
    Prompt(
        name="cluster_health",
        title="Check the cluster",
        description="Nodes, agents, memory, running work and anything the "
        "doctor would flag.",
        template=(
            "Give me a health check of this Spark Pulse cluster.\n\n"
            "Use list_nodes (state, agent version and whether it is current), "
            "get_memory (free GPU memory, unattributed memory, GPU processes "
            "that belong to no run) and list_deployments (what is live, anything "
            "in error or unknown). For any node that looks wrong, run "
            "diagnose_node.\n\n"
            "Answer with one line per node, then the problems in order of "
            "severity, each with the tool call that would fix it. Change "
            "nothing."
        ),
    ),
    Prompt(
        name="benchmark_run",
        title="Benchmark a run",
        description="Benchmark a live run and compare it with the last result "
        "for the same recipe.",
        arguments=(
            Argument("run", "The run (deployment) id. It must be serving chat.", True),
        ),
        embed=mcp_resources.SCHEME + "runs/{run}",
        template=(
            "Benchmark the Spark Pulse run `{run}`, which is attached.\n\n"
            "Check it is `running` and serves chat. Start it with run_benchmark "
            "(the Quick check parameters are enough), and wait with "
            "get_benchmark until `view.state` is `measured`. `view.change` is "
            "how it moved from the previous benchmark of the same recipe, "
            "engine, nodes and settings. To set it beside a specific earlier "
            "one, find that one with list_recipe_benchmarks and call "
            "compare_benchmarks with both ids.\n\n"
            "Report the headline figure with its condition, the time to first "
            "word, and the change as a percentage with whether it is better or "
            "worse. If `view.state` is `failed`, report the reason it gives."
        ),
    ),
]

PROMPTS_BY_NAME: dict[str, Prompt] = {p.name: p for p in PROMPTS}

__all__ = ["PROMPTS", "PROMPTS_BY_NAME", "Argument", "Prompt"]
