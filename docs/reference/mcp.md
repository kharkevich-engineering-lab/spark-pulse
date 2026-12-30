---
title: MCP
description: Connect an MCP client to Spark Pulse and look up every tool, resource and prompt it offers.
---

Spark Pulse offers everything its REST API does as [Model Context Protocol](https://modelcontextprotocol.io) tools: browse recipes, plan and start runs on one node or several, read logs, events and engine metrics, download and copy models, pull and sync images, add nodes and install their agents, run the doctor, configure the fabric, benchmark, and change settings.

## Two ways in

**Streamable HTTP**, on the app itself at `/mcp`. It follows the app's authentication: open while sign-in is off, OAuth 2.1 while it is on.

**stdio**, for clients that start a process. `spark-pulse mcp` is a bridge: it forwards each message to a control plane's `/mcp`, so it works from any machine with spark-pulse installed. Nothing extra to install.

```bash
spark-pulse mcp                                    # the control plane on this machine
spark-pulse mcp --url http://spark-a:8100
SPARK_PULSE_URL=http://spark-a:8100 spark-pulse mcp
```

With sign-in on, the bridge signs in the way any native OAuth client does: the first call opens your browser (the URL is also printed to stderr), you approve it, and the code comes back to a loopback port. It keeps its tokens in `~/.config/spark-pulse/mcp-bridge.json` (0600) and refreshes them as they expire, so the browser opens once. Streams are relayed message by message, so progress and `subscriptions/listen` work through it, and a `notifications/cancelled` closes the request.

With several control planes ([HA](../guide/ha-runbook.md)), `/mcp` may be called on any replica: a standby proxies it to the leader, so the tools and their results are the leader's. Minting a join token and admitting or denying a node are not MCP tools, by design: a client must not approve its own join.

## Protocol versions

The endpoint serves both eras of the protocol, because clients speak both:

| Revision | How a client talks to it |
|---|---|
| **2026-07-28** (stateless) | Every request carries `io.modelcontextprotocol/protocolVersion` and `clientCapabilities` in `params._meta`, and mirrors the version, the method and the name (a tool's or prompt's name, a resource's URI, a task's id) into the `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` headers. A header that disagrees with the body is refused with `-32020`. An unknown version is refused with `-32022`, listing the versions supported. `server/discover` returns the server's versions, capabilities, identity and instructions. Results carry `resultType`, and `serverInfo` in `_meta`. The lists carry `ttlMs`/`cacheScope`. |
| **2025-11-25**, **2025-06-18**, **2025-03-26**, 2024-11-05 | The client opens with `initialize`, which negotiates one of these. Requests without an `MCP-Protocol-Version` header are taken as 2025-03-26. Batches are accepted for that revision only. |

Neither era gets a session: no `Mcp-Session-Id` is ever minted. A request that asks for progress, and every `subscriptions/listen`, is answered as an SSE stream (`Accept: text/event-stream`); everything else is plain JSON. `GET` and `DELETE` on `/mcp` answer `405`, which is what every revision names for a server with no standalone stream and no session to end. A notification is acknowledged with `202` and no body. A foreign `Origin` is refused with `403`.

## How the tools are implemented

```mermaid
flowchart LR
  C["MCP client"] -->|"Streamable HTTP"| M["/mcp"]
  S["spark-pulse mcp (stdio)"] -->|"HTTP + OAuth"| M
  M -->|"in-process"| R["REST API"]
  R --> T["tools/*"]
```

Every tool is one request against the app's own REST API, made in-process. A path argument cannot leave its route: a slash in a one-segment placeholder, a `.` or `..` segment and an encoded separator are refused before any request is made. So MCP behaviour *is* REST behaviour. There is no second implementation to drift, and a fix to an endpoint is a fix to the tool. `spark_pulse/mcp_tools.py` holds the catalogue, one row per tool naming its route, and `tests/test_mcp.py` holds that catalogue to the router. Every REST route must have a tool or a stated reason not to. The routes without a tool are listed [below](#routes-without-a-tool).

**Errors the model can act on.** A refusal from the REST API comes back as a tool result with `isError: true`, carrying the endpoint's own status and `detail`, for example a blocked pre-flight with every failed check, or `missing_model` with the model to fetch. Bad arguments come back the same way, naming the argument. Only an unknown tool or a malformed request is a JSON-RPC error.

**Long calls.** Each tool has a time budget: one minute for most, and from two to fifteen minutes for plans, deploys, installs, repairs and model and image transfers. A call that outlives its budget is *not* cancelled: a deploy or an agent install cut off halfway would leave nodes in a state nobody asked for. The tool answers that the call is still running, and the model reads the outcome with the matching list or get tool. Two things make that better for a client that can use them; see [Progress](#progress) and [Tasks](#tasks).

**Annotations.** Every tool carries `readOnlyHint`, `destructiveHint`, `idempotentHint` and `openWorldHint`, so a client can auto-approve the reads and ask before a stop, a delete or a fabric change.

## Connect a client

### Sign-in off

Nothing is asked. Point the client at `http://<host>:8100/mcp`:

```bash
# Claude Code
claude mcp add --transport http spark-pulse http://spark-01:8100/mcp

# Any client that starts a process: the stdio bridge
spark-pulse mcp --url http://spark-01:8100
```

A client that connects to a URL (Claude Desktop custom connectors, Cursor, VS Code) takes the endpoint:

```json
{ "mcpServers": { "spark-pulse": { "url": "http://spark-01:8100/mcp" } } }
```

A client that starts a process takes the bridge. `SPARK_PULSE_URL` replaces `--url`:

```json
{
  "mcpServers": {
    "spark-pulse": {
      "command": "spark-pulse",
      "args": ["mcp"],
      "env": { "SPARK_PULSE_URL": "http://spark-01:8100" }
    }
  }
}
```

To check by hand, send a JSON-RPC request. No session is needed:

```bash
curl -s http://spark-01:8100/mcp \
  -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq '.result.tools | length'
```

### Sign-in on

`/mcp` takes an OAuth access token and nothing else, so the client has to sign in once. Use the same command; the client finds the sign-in itself ([how, below](#oauth-21-with-sign-in-on)):

```bash
claude mcp add --transport http spark-pulse https://spark.example.com/mcp
```

Then authenticate from the client (in Claude Code, `/mcp`, pick `spark-pulse`). Your browser opens at Spark Pulse, you sign in with your identity provider, and you approve the client. The stdio bridge does the same on its first call and keeps its tokens in `~/.config/spark-pulse/mcp-bridge.json`:

```bash
spark-pulse mcp --url https://spark.example.com
```

Clients refuse an `http://` sign-in address that is not `localhost`, so serve Spark Pulse over TLS and set `external_url` ([Configuration](configuration.md)). **Settings, Access** in the app shows the endpoint for the host it runs on, these snippets filled in, and the tools this build exposes. It also lists the clients that hold a grant, and disconnects one.

## Example: run a model

The same steps as [the API example](api.md#example-run-a-model), as tool calls. Each call below is a `tools/call` with the tool's name and arguments:

| Step | Tool | Arguments |
|---|---|---|
| Start | `create_deployment` | `{"recipe_id": "bundled/qwen2.5-0.5b-instruct", "name": "demo"}` |
| Wait | `get_deployment` | `{"id": "<id>"}`, until `phase` is `running` |
| Ask | `check_model` | `{"run_id": "<id>"}`, one small request and a verdict (answers `409` while `playground_enabled` is off) |
| Stop | `stop_deployment` | `{"id": "<id>"}` |
| Remove | `remove_deployment` | `{"id": "<id>", "remove": true}` |

A blocked pre-flight comes back as a tool result with `isError: true` and the whole report. A client that supports [Progress](#progress) or [Tasks](#tasks) is told as the run comes up, so it need not poll.

## The tools

Generated from `spark_pulse/mcp_tools.py` by `scripts/generate-reference.py`. *Kind* is `read` (no change), `write`, or `destructive` (a stop, delete or other loss: a client that supports it asks first, see [Confirmation](#confirmation-before-a-destructive-tool)).

<!-- generated:mcp-tools -->
| Tool | Kind | REST route | What it does |
|---|---|---|---|
| `get_config` | read | `GET /api/config` | Which features this control plane has on (benchmarking, MCP, auth) and its version |
| `get_control_plane_health` | read | `GET /api/health` | Whether this control plane is working: the database, each background loop (when it last passed, its last error), the control node's own agent and the scheduler. |
| `get_settings` | read | `GET /api/settings` | Every setting: the editable ones, the environment block (reported, not editable) and the derived cluster block |
| `get_update` | read | `GET /api/update` | The running version of the control plane and the newest release on PyPI. `update_available` is null when that is not known: the check is off, PyPI could not be asked, or this is a dev build |
| `get_upgrade` | read | `GET /api/update/upgrade` | Whether the control plane can upgrade itself and to what, the reasons when it cannot, the work a restart would end, and the last attempt with its step and result |
| `update_settings` | write | `PUT /api/settings` | Change editable settings. `changes` is a partial settings object with the keys get_settings reports as editable, e.g. {"benchmarking_enabled": true} or {"memory": {"compact_before_launch": true}}. A nested block (docker, memory, mod, doctor, models, image_registry) is merged onto what is stored: only the keys you give are written, the rest stay. |
| `get_secrets` | read | `GET /api/settings/secrets` | Which secrets are set. Values come back masked, never in clear. |
| `set_secret` | write | `PUT /api/settings/secrets` | Store a secret (today: hf_token, the Hugging Face token). |
| `delete_secret` | destructive | `DELETE /api/settings/secrets/{key}` | Remove a stored secret |
| `list_recipes` | read | `GET /api/recipes` | Every recipe (bundled, custom and installed from OCI collections), each with `fit` (runs · unknown · wont_run on this fleet) and `serves` (chat, embedding, image, video, speech, transcription, music or decision) |
| `get_recipe` | read | `GET /api/recipes/{recipe_id:path}` | One recipe in full: model, engines it runs on, parameters, mods, `fit` and `serves` |
| `validate_recipe` | read | `POST /api/custom-files/recipes/validate` | Check recipe YAML with the same parser a deploy uses, without saving it |
| `list_custom_recipes` | read | `GET /api/custom-files/recipes/list` | The recipes written on this control plane (custom/…) |
| `get_custom_recipe` | read | `GET /api/custom-files/recipes/{recipe_id:path}` | A custom recipe's YAML |
| `save_custom_recipe` | write | `PUT /api/custom-files/recipes/{recipe_id:path}` | Create or replace a custom recipe from YAML. Validate it first with validate_recipe |
| `delete_custom_recipe` | destructive | `DELETE /api/custom-files/recipes/{recipe_id:path}` | Remove a custom recipe file |
| `get_recipe_customization` | read | `GET /api/recipes/customize/{recipe_id:path}` | The saved overrides applied on top of a recipe, if any |
| `save_recipe_customization` | write | `PUT /api/recipes/customize/{recipe_id:path}` | Save overrides applied whenever this recipe is deployed (the same object the recipe page's Customize dialog writes) |
| `delete_recipe_customization` | destructive | `DELETE /api/recipes/customize/{recipe_id:path}` | Drop a recipe's saved overrides |
| `list_mods` | read | `GET /api/mods` | Every mod a recipe can name |
| `get_mod` | read | `GET /api/mods/{mod_id}` | One mod and its files |
| `list_custom_mods` | read | `GET /api/custom-files/mods/list` | The mods written on this control plane |
| `get_custom_mod` | read | `GET /api/custom-files/mods/{mod_id:path}` | A custom mod's files |
| `save_custom_mod` | write | `PUT /api/custom-files/mods/{mod_id:path}` | Create a custom mod from its files, or write them into one that exists; on_existing says what happens to its other files |
| `delete_custom_mod` | destructive | `DELETE /api/custom-files/mods/{mod_id:path}` | Remove a custom mod |
| `list_oci_registries` | read | `GET /api/oci/registries` | The registries recipe collections come from (credentials masked) |
| `add_oci_registry` | write | `POST /api/oci/registries` | Add a registry to fetch recipe collections from |
| `update_oci_registry` | write | `PUT /api/oci/registries/{name}` | Change a registry's url, enabled, default or auth |
| `delete_oci_registry` | destructive | `DELETE /api/oci/registries/{name}` | Remove a registry; recipes already installed from it stay |
| `test_oci_registry` | read | `GET /api/oci/registries/{name}/test-connection` | Try to reach a registry with its configured credentials |
| `list_oci_registry_versions` | read | `GET /api/oci/registries/{name}/versions` | The version tags a registry offers |
| `list_oci_collections` | read | `GET /api/oci/collections` | The recipe collections the registries offer |
| `list_collection_recipes` | read | `GET /api/oci/collections/{name}/recipes` | The recipes one collection offers |
| `get_collection_state` | read | `GET /api/oci/collections/{name}/state` | Per recipe of a collection: not_installed · installed · update · local_edits · removed, and the action each allows |
| `apply_collection` | write | `POST /api/oci/collections/{name}/apply` | Install or update the named recipes of a collection, one result each. |
| `install_collection` | write | `POST /api/oci/install` | Install every recipe of a collection |
| `install_oci_recipe` | write | `POST /api/oci/recipes/install` | Install a single recipe from a collection |
| `update_oci_recipe` | write | `POST /api/oci/recipes/update/{recipe_name}` | Update an installed recipe to its collection's newest version |
| `uninstall_oci_recipe` | destructive | `DELETE /api/oci/recipes/{recipe_name}` | Remove a recipe installed from a collection |
| `check_oci_updates` | read | `GET /api/oci/check` | Which installed recipes have a newer version in their collection |
| `apply_oci_updates` | write | `POST /api/oci/update` | Apply updates check_oci_updates found. `updates` is that list (or a subset of it). |
| `list_oci_recipe_meta` | read | `GET /api/oci/recipes/meta` | Where each installed OCI recipe came from: collection, version, digest |
| `get_oci_recipe_meta` | read | `GET /api/oci/recipes/meta/{recipe_name}` | Where one installed OCI recipe came from |
| `get_oci_auto_update` | read | `GET /api/oci/auto-update/settings` | Whether recipe auto-update is on, and whether it replaces local edits |
| `set_oci_auto_update` | write | `PUT /api/oci/auto-update/settings` | Turn recipe auto-update on or off |
| `run_oci_auto_update` | write | `POST /api/oci/auto-update/run` | Run the recipe auto-update once, now, whether or not it is switched on |
| `clear_oci_cache` | write | `POST /api/oci/cache/clear` | Drop cached collection pulls, so the next read fetches again |
| `list_engines` | read | `GET /api/engines` | Serving engines and their variants: capabilities, image ref and digest, platforms, enabled or not |
| `get_engine` | read | `GET /api/engines/{engine}`, `GET /api/engines/{engine}/{variant}` | One engine variant's spec in full |
| `refresh_engines` | write | `POST /api/engines/refresh` | Fetch the configured engine indexes again now |
| `render_launch` | read | `POST /api/engines/render` | Dry run: the per-rank launch command a recipe would get on an engine |
| `list_deployments` | read | `GET /api/deployments` | Every run, live and finished. `phase` is the one state to read (queued · pulling · starting · running · stopping · stopped · deleting · error · unknown); `serves` is what it was started as. |
| `get_deployment` | read | `GET /api/deployments/{id}` | One run, probed now: phase, ranks and their nodes, port, endpoint, error message |
| `plan_deployment` | read | `POST /api/deployments/plan` | Dry run a deploy without starting anything: engine, image, model and whether it is downloaded, mods, the port, the rendered command, the memory budget per node and warnings. |
| `plan_kubernetes` | read | `POST /api/deployments/plan/kubernetes` | The same run rendered as Kubernetes manifests, never applied, with findings for what the manifests needed that the run does not say |
| `run_preflight` | read | `POST /api/preflight/run` | Check every node a deploy would touch: image, GPU, memory budget, ports, fabric, disk. |
| `create_deployment` | write | `POST /api/deployments` | Deploy a recipe. With no `nodes` it goes to the node with room, not always the control node, and the answer and the run's record carry `placement` (which node and why); it is refused with each node's figure when it fits nowhere. |
| `stop_deployment` | destructive | `DELETE /api/deployments/{id}` | Stop a live run; its record stays as history. A run that has already ended is left as it is (`noop: true`), so asking again is safe. |
| `remove_deployment` | destructive | `DELETE /api/deployments/{id}` | Delete a run's record and history, stopping its containers first when it is still live. |
| `get_deployment_logs` | read | `GET /api/deployments/{id}/logs` | The last lines of a run's engine log |
| `get_deployment_events` | read | `GET /api/deployments/{id}/events` | A run's timeline, newest first: pulls, launches, readiness, errors |
| `get_deployment_metrics` | read | `GET /api/deployments/{id}/metrics` | The engine's own metrics for the last hour: token throughput, requests, KV cache. |
| `list_scheduled_deploys` | read | `GET /api/scheduled-deploys` | Runs waiting for their model download to finish |
| `get_scheduled_deploy` | read | `GET /api/scheduled-deploys/{entry_id}` | One scheduled run and its download |
| `schedule_deployment` | write | `POST /api/scheduled-deploys` | Start the model's download and deploy this request when it finishes. |
| `cancel_scheduled_deploy` | destructive | `DELETE /api/scheduled-deploys/{entry_id}` | Cancel a scheduled run, and its download unless cancel_download is false |
| `list_benchmarks` | read | `GET /api/benchmarks` | Every benchmark, newest first. Each has a view: its kind, whether it is measuring, failed (with the reason), measured nothing or measured, the headline figure and the figures with the direction of each (higher or lower is better), and the change against the previous benchmark of the same recipe, engine, node count and settings. |
| `check_model` | write | `POST /api/playground/{run_id}/check` | Check that a running model works: one small, safe request for what the run serves (a short chat, a vector, a typed question, a picture, a spoken phrase, a transcribed clip). |
| `get_benchmark` | read | `GET /api/benchmarks/{id}` | One benchmark in full: its view, the settings it asked for, and for a chat benchmark the speed against users, the first-token time against prompt length and the table of tests |
| `latest_benchmarks_by_recipe` | read | `GET /api/benchmarks/latest-by-recipe` | The newest benchmark result for each recipe, keyed by recipe id; a recipe measured on a second engine has that result too, keyed <recipe id>@<engine> |
| `list_recipe_benchmarks` | read | `GET /api/benchmarks/recipe/{recipe_id}`, `GET /api/benchmarks/recipe/{recipe_id}/latest` | Every benchmark of one recipe, or only the newest |
| `run_benchmark` | write | `POST /api/benchmarks` | Benchmark a running run: a chat run with llama-benchy, a run that serves pictures or clips by timing them (seconds for one), a run that serves embeddings by timing batches of texts (texts a second), a speech run by timing spoken phrases (seconds of work a second of speech, and the first sound), a transcription run by transcribing a packaged recording (seconds a second of audio, word error rate), a music run by timing songs (seconds of work a second of track), a decision run by asking packaged typed questions (accuracy, Brier and ECE raw and after fitting temperatures, seconds a question and a batch). |
| `compare_benchmarks` | read | `POST /api/benchmarks/compare` | Compare benchmark runs of one kind against a base: each figure at least two have, grouped, with every run's change from the base and whether it is better or worse (by the figure's direction), and what the runs asked for differently. |
| `delete_benchmark` | destructive | `DELETE /api/benchmarks/{id}` | Remove a benchmark result |
| `list_models` | read | `GET /api/models` | The models in the cache, with size and verification state |
| `get_model` | read | `GET /api/models/{model_id:path}` | One cached model: revisions, files, size, verification |
| `get_model_presence` | read | `GET /api/models/{model_id:path}/presence` | Ask each node whether it holds a verified copy of a model |
| `verify_model` | read | `GET /api/models/{model_id:path}/verify` | Check the local copy of a model against its manifest |
| `download_model` | write | `POST /api/models/download` | Start downloading a model into the cache and return the job. |
| `model_download_status` | read | `GET /api/models/downloads`, `GET /api/models/downloads/{job_id}` | One download job by id, or every job when job_id is omitted |
| `cancel_model_download` | destructive | `POST /api/models/downloads/{job_id}/cancel` | Stop a model download between files |
| `sync_model` | write | `POST /api/models/{model_id:path}/sync` | Replicate a verified model to nodes over the fabric where there is one, verified on each before it counts |
| `delete_model` | destructive | `DELETE /api/models/{model_id:path}` | Remove a model from the cache here and on the nodes named. |
| `list_model_sources` | read | `GET /api/models/sources` | Where models are downloaded from |
| `set_model_sources` | write | `PUT /api/models/sources` | Replace the model source list |
| `list_images` | read | `GET /api/images` | The engine image catalogue: which images are present, size, engine, and whether a newer digest exists |
| `pull_image` | write | `POST /api/images/pull` | Start pulling an engine image and return the job |
| `image_pull_status` | read | `GET /api/images/pulls`, `GET /api/images/pulls/{job_id}` | One image pull job by id, or every job when job_id is omitted |
| `cancel_image_pull` | destructive | `POST /api/images/pulls/{job_id}/cancel` | Stop an image pull |
| `get_image_presence` | read | `GET /api/images/presence` | Ask each node whether it holds an image, and at which digest |
| `sync_image` | write | `POST /api/images/sync` | Make nodes hold an image, pulled through the control node's registry |
| `delete_image` | destructive | `DELETE /api/images` | Remove an image here, and on the nodes named. Refused while a run uses it. |
| `get_image_registry` | read | `GET /api/images/registry` | The control node's image registry: running, address, what it holds |
| `start_image_registry` | write | `POST /api/images/registry/start` | Start the control node's image registry |
| `stop_image_registry` | destructive | `POST /api/images/registry/stop` | Stop the control node's image registry (its blobs stay on disk) |
| `seed_image_registry` | write | `POST /api/images/registry/seed` | Copy an image into the control node's registry, digest preserved |
| `list_nodes` | read | `GET /api/nodes` | Every node: address, role, state, agent connection and currency, platform, fabric |
| `get_node` | read | `GET /api/nodes/{node_id}` | One node by id |
| `discover_nodes` | read | `GET /api/nodes/discover` | Look for Spark Pulse peers announcing themselves over mDNS |
| `get_node_diagnostics` | read | `GET /api/nodes/diagnostics` | The agent transport's state: which agents are connected and why the others are not |
| `add_node` | write | `POST /api/nodes` | Register a machine as a node. Install its agent next with get_node_host_key and install_node_agent. |
| `update_node` | write | `PATCH /api/nodes/{node_id}` | Change a node's editable fields (name, address, ssh_user, interfaces, schedulable: false keeps new runs off it, existing runs are untouched; refused when it would leave no schedulable node) |
| `remove_node` | destructive | `DELETE /api/nodes/{node_id}` | Drop a node from the registry. Its agent and its files are left alone. |
| `get_node_host_key` | read | `GET /api/nodes/{node_id}/host-key` | The node's SSH host key fingerprint. Show it to the operator and have them confirm it before install_node_agent. |
| `install_node_agent` | write | `POST /api/nodes/{node_id}/install` | Install, enrol and start the agent on a registered node over SSH. auth control_plane_key needs no secret; password and key pass their secret through this conversation |
| `update_node_agent` | write | `POST /api/nodes/{node_id}/update` | Push the shipped agent to a peer over its agent stream |
| `get_node_signals` | read | `GET /api/nodes/{node_id}/signals` | Memory pressure (PSI) and reclaim, compaction, OOM and swap rates for a node over the last hour, sampled every 5 seconds from its agent. |
| `get_node_health` | read | `GET /api/nodes/{node_id}/health` | The doctor's light checks as the background sweep last read them through the node's agent: findings (check, status, detail, remedy), when the node last answered, and `stale` with a reason when it could not be asked at the last sweep (the findings are then its previous ones, never a clean bill). |
| `get_node_doctor_history` | read | `GET /api/nodes/{node_id}/doctor/history` | The doctor's kept history for a node, newest first: reads that found something or whose statuses changed (`diagnose`), each `treat`, one `repair` row per step (`via` helper, ssh or human, and whether it `applied`) and the sweep's `transition`s, with who ran it and how it was triggered. |
| `get_node_events` | read | `GET /api/nodes/{node_id}/events` | The durable timeline of what a node's host reported, newest first: GPU Xid errors, OOM kills, reclaim stalls, RDMA registration failures, each with the process and container where there is one. |
| `get_node_helper` | read | `GET /api/nodes/{node_id}/helper` | The state of a node's two helper services, serve and actions, each running, stopped, absent, incompatible, refused or unknown (an agent too old to ask, or a node that could not be asked), with version, capabilities and what each cannot offer here |
| `set_gpu_wired_limit` | write | `POST /api/nodes/{node_id}/gpu-wired-limit` | How much of a Mac's memory its GPU may keep, in MB; 0 lets macOS choose. |
| `get_gpu_clock_limit` | read | `GET /api/nodes/{node_id}/gpu-clock-limit` | The graphics clock limit this app set on a node (0 for none), the GPU's own maximum, whether it is kept across a reboot (persisted) and whether it has been applied since the node last started (active). |
| `set_gpu_clock_limit` | write | `POST /api/nodes/{node_id}/gpu-clock-limit` | Keep a GB10's graphics clock at or below a limit in MHz (1400 up to the GPU's maximum; 2200 is the suggested value), or 0 to take away any limit and reset the clocks. |
| `tidy_node_memory` | write | `POST /api/nodes/{node_id}/memory/tidy` | Drop the page cache and compact free memory on one node, so an engine can get a block of memory the GPU driver can use. |
| `list_trial_runs` | read | `GET /api/trials/runs` | The chat runs serving on a node, which a before-and-after measurement can use, and how many minutes it takes |
| `list_setting_trials` | read | `GET /api/trials` | Measurements of a node setting, newest first, of one node when node_id is given |
| `get_setting_trial` | read | `GET /api/trials/{trial_id}` | Its legs, which are benchmarks (compare them on the compare page), the verdict in speed, temperature and power (or that none is measurable), and whether the setting was put back |
| `start_setting_trial` | write | `POST /api/trials` | Benchmark a run that is ALREADY serving nine times (a thrown-away warm-up, then A B B A B A A B) while the GPU clock limit alternates on EVERY node of the run, then say whether decode speed was faster, slower or not measurably different, with temperature and power beside it. |
| `cancel_setting_trial` | write | `POST /api/trials/{trial_id}/cancel` | Stop it now and put the setting back as it was |
| `stop_restoring_setting_trial` | write | `POST /api/trials/{trial_id}/stop-restoring` | Give up putting a setting back after a measurement that could not reach a node: the debt is dropped with a note naming what the node may still hold, and the node is free for another measurement |
| `apply_setting_trial_anyway` | write | `POST /api/trials/{trial_id}/apply` | After a measurement that ended without an answer (too much other traffic, or a figure missing) and put every node back: set the tried value on every node of the run anyway, on the person's say-so |
| `keep_setting_trial` | write | `POST /api/trials/{trial_id}/keep` | After a completed measurement: record that the tried value stays |
| `undo_setting_trial` | write | `POST /api/trials/{trial_id}/undo` | After a completed measurement: put the setting back as it was before the trial (keeping the tried value needs no call) |
| `probe_node_outbound` | write | `POST /api/nodes/{node_id}/outbound-probe` | Check now whether a node reaches the Hugging Face Hub and the image registries (one HEAD and one GET /v2/ each, no credential). |
| `diagnose_node` | read | `GET /api/nodes/{node_id}/doctor` | Run the doctor on a node (read-only): docker, GPU runtime, sudoers, cache ownership, memory tuning. |
| `treat_node` | destructive | `POST /api/nodes/{node_id}/doctor` | Repair the doctor's fixable-here findings and check again, each by the way the node allows: its privileged helper, SSH with sudo, or the line to run on that machine (repairs[].via says which). |
| `get_fabric` | read | `GET /api/fabric` | Each node's ConnectX ports and addresses, and the plan that would address them |
| `apply_fabric` | destructive | `POST /api/fabric/apply` | Apply the fabric plan through each node's agent (nmcli), then read the ports back and ping the peers |
| `run_discovery` | read | `POST /api/discovery` | Discover this machine's interfaces and fabric |
| `get_discovery_validation` | read | `GET /api/discovery/validation` | Check the discovered network against what a cluster needs |
| `get_memory` | read | `GET /api/memory` | Every node's GPU, memory, disk and GPU processes, each asked through its own agent. |
| `get_usage_history` | read | `GET /api/memory/history` | GPU utilization, temperature, power, memory in use and the traffic of each RoCE port (Gbit/s, RDMA included) for every node (or one), sampled every 10 seconds from its agent. |
| `kill_gpu_process` | destructive | `DELETE /api/memory/processes/{pid}` | End a GPU process on a node. A process of one of our runs is ended by stopping its container. |
| `list_cache` | read | `GET /api/cache` | Every node's engine caches and their sizes |
| `clean_cache` | destructive | `POST /api/cache/clean` | Empty one engine cache on one node |
| `clean_all_caches` | destructive | `POST /api/cache/clean-all` | Empty every engine cache on one node, except the model cache |
<!-- /generated:mcp-tools -->

## Routes without a tool

<!-- generated:mcp-excluded -->
| Route | Why it is not a tool |
|---|---|
| `DELETE /api/assistant/conversations` | a person's conversations with the app's own assistant and what it keeps in mind for them; an MCP client keeps its own |
| `DELETE /api/assistant/conversations/{conversation_id}` | a person's conversations with the app's own assistant and what it keeps in mind for them; an MCP client keeps its own |
| `DELETE /api/assistant/memory` | a person's conversations with the app's own assistant and what it keeps in mind for them; an MCP client keeps its own |
| `DELETE /api/assistant/memory/{memory_id}` | a person's conversations with the app's own assistant and what it keeps in mind for them; an MCP client keeps its own |
| `DELETE /api/nodes/join-tokens/{token_id}` | revoking a join token is the operator's half of minting one; the credential is never in a tool's reach, so neither is ending it |
| `DELETE /api/oauth/grants/{client_id:path}` | disconnecting an MCP client is the operator's decision, made in the browser; a tool for it would let one client cut off another |
| `GET /api/assistant` | which running model answers in the app's own assistant; an MCP client brings its own model |
| `GET /api/assistant/conversations` | a person's conversations with the app's own assistant and what it keeps in mind for them; an MCP client keeps its own |
| `GET /api/assistant/conversations/{conversation_id}` | a person's conversations with the app's own assistant and what it keeps in mind for them; an MCP client keeps its own |
| `GET /api/assistant/memory` | a person's conversations with the app's own assistant and what it keeps in mind for them; an MCP client keeps its own |
| `GET /api/mcp/tools` | the Settings page's copy of this catalogue; a client reads it with tools/list |
| `GET /api/oauth/grants` | the credentials MCP clients hold are the operator's to manage, from Settings → Access, not something a client lists about the others |
| `GET /api/playground/runs` | the picker's list of ready runs for the page; list_deployments says the same to a tool, with every run |
| `GET /api/playground/{run_id}/voices` | the speech panel's voice list; it has no use apart from the page |
| `POST /api/assistant/turn` | the app's assistant calls these same tools; a tool for it would be a model asking a model |
| `POST /api/custom-files/mods/upload` | a multipart upload; save_custom_mod takes the files themselves |
| `POST /api/custom-files/recipes/upload` | a multipart file upload; save_custom_recipe takes the YAML itself |
| `POST /api/deployments/placement` | the picker's line for where a run with no node would go; plan_deployment carries the same `placement` to a tool |
| `POST /api/nodes/join-tokens` | a join token is a credential that lets a machine enrol; it is minted by the operator, in the browser or `spark-pulse node join-token`, never by a tool call |
| `POST /api/nodes/{node_id}/admit` | admitting a node that joined with a token is the human approval the token flow exists to require; a client must not approve its own join |
| `POST /api/nodes/{node_id}/deny` | the other half of the operator's approval decision, kept with admit |
| `POST /api/nodes/{node_id}/helper/install` | it takes a login and a sudo password to put a root service on a node: the operator's to type in the browser. treat_node installs the helper where no secret is needed |
| `POST /api/oci/background/start` | the updater's process lifecycle; set_oci_auto_update governs it |
| `POST /api/oci/background/stop` | the updater's process lifecycle; set_oci_auto_update governs it |
| `POST /api/playground/{run_id}/chat` | a streamed conversation for a person at the page; a tool has check_model to know the run answers |
| `POST /api/playground/{run_id}/decision` | an interactive panel of the page; check_model covers whether the run works |
| `POST /api/playground/{run_id}/embeddings` | an interactive panel of the page; check_model covers whether the run works |
| `POST /api/playground/{run_id}/image` | an interactive panel of the page that returns a picture; check_model covers whether the run works |
| `POST /api/playground/{run_id}/speech` | an interactive panel of the page that returns audio; check_model covers whether the run works |
| `POST /api/playground/{run_id}/transcription` | an interactive panel of the page that takes an uploaded recording; check_model covers whether the run works |
| `POST /api/update/upgrade` | installing a release and restarting the control plane is the operator's decision, made in the console or with `spark-pulse upgrade`; a tool call would end the session that made it |
<!-- /generated:mcp-excluded -->

`create_deployment` takes everything a deploy does: `recipe_id`, `name`, `engine`, `variant`, `model`, `params`, `extra_args`, `nodes` (node addresses, head first) and `allow_missing_model`, plus `skip_preflight`. `plan_deployment`, `run_preflight` and `schedule_deployment` take the same knobs. `tools/list` gives each tool's full schema, and `server/discover`'s `instructions` give the model the usual sequence: plan, pre-flight, create, then poll `get_deployment`.

Three tools pass a secret through the conversation: `set_secret`, and `install_node_agent` with `password` or `key` auth. `install_node_agent` with `control_plane_key` needs none. Prefer the UI for the others when that matters.

## Beyond tools

Everything below is optional in the spec, and every one of it is served. `server/discover` (and, for a 2025 client, `initialize`) lists the capabilities.

### Resources

The cluster's state, readable by URI, each one a read-only tool under another name (so a resource returns exactly what the tool does):

<!-- generated:mcp-resources -->
| URI | Same as tool | Kind | What it is |
|---|---|---|---|
| `spark-pulse://runs` | `list_deployments` | list | Every run, live and finished. |
| `spark-pulse://nodes` | `list_nodes` | list | The nodes and their agents. |
| `spark-pulse://memory` | `get_memory` | list | GPU, memory and disk on every node, and the GPU processes. |
| `spark-pulse://recipes` | `list_recipes` | list | Every recipe, with whether it fits this fleet. |
| `spark-pulse://models` | `list_models` | list | Downloaded models. |
| `spark-pulse://images` | `list_images` | list | Engine images on this node. |
| `spark-pulse://engines` | `list_engines` | list | The engine registry. |
| `spark-pulse://benchmarks` | `list_benchmarks` | list | Benchmark results. |
| `spark-pulse://settings` | `get_settings` | list | Settings, secrets masked. |
| `spark-pulse://scheduled-deploys` | `list_scheduled_deploys` | list | Runs waiting for their model to download. |
| `spark-pulse://runs/{id}` | `get_deployment` | template | One run: phase, nodes, ports, error. |
| `spark-pulse://runs/{id}/logs` | `get_deployment_logs` | template | The last lines of a run's logs. |
| `spark-pulse://runs/{id}/events` | `get_deployment_events` | template | A run's stored event timeline, newest first. |
| `spark-pulse://runs/{id}/metrics` | `get_deployment_metrics` | template | The last hour of a run's engine metrics. |
| `spark-pulse://nodes/{node_id}` | `get_node` | template | One node and its agent. |
| `spark-pulse://recipes/{recipe_id}` | `get_recipe` | template | One recipe. |
| `spark-pulse://models/{model_id}` | `get_model` | template | One downloaded model. |
| `spark-pulse://benchmarks/{id}` | `get_benchmark` | template | One benchmark result. |
<!-- /generated:mcp-resources -->

`resources/list` and `resources/templates/list` give them; `resources/read` reads one as `application/json`. A variable is percent-encoded, so a recipe id with a slash is `spark-pulse://recipes/bundled%2Fqwen3.8-27b`. An unknown URI is `-32602` *Resource not found*. Live state carries `ttlMs: 0`; recipes and engines, a minute.

### Prompts

<!-- generated:mcp-prompts -->
| Prompt | Arguments | What it does |
|---|---|---|
| `deploy_recipe` | `recipe` (required), `nodes` | Check that a recipe fits, plan it, pre-flight it, start it and watch it until it serves. |
| `diagnose_run` | `run` (required) | Explain why a run failed or is not serving, from its record, events and logs. |
| `cluster_health` |  | Nodes, agents, memory, running work and anything the doctor would flag. |
| `benchmark_run` | `run` (required) | Benchmark a live run and compare it with the last result for the same recipe. |
<!-- /generated:mcp-prompts -->

### Completion

`completion/complete` fills a prompt argument or a template variable from the matching list: run ids, recipe ids, node ids and addresses, model ids, benchmark ids. Prefix matches first, at most a hundred.

### Confirmation before a destructive tool

A client that declares form elicitation (`clientCapabilities.elicitation`) is asked before any tool marked destructive runs: the call is answered with `resultType: "input_required"` and one `elicitation/create` form (*Go ahead?*), and the client retries the same call with `inputResponses` and the `requestState` it was given. Anything but an accepted *yes* runs nothing. The `requestState` is signed by this process and bound to the caller, the tool and its exact arguments, five minutes and one use, so it cannot be replayed, reused for another call or forged. A client that cannot ask (and every 2025 client) gets the tool run as before.

### Progress

A `tools/call` carrying `_meta.progressToken`, sent with `Accept: text/event-stream`, is answered as a stream of `notifications/progress` and then the result. A call that is merely slow sends a note every five seconds. A call that *starts* something — `create_deployment`, `download_model`, `pull_image`, `run_benchmark` — is followed to its end within the tool's budget, each reading a notification (*download running 42% (model-00003.safetensors)*), and its result is `{response, outcome}`: what the call answered and the last reading. An operation that ended in failure is a tool error. Closing the stream cancels the wait, never the work.

### Tasks

A client that declares the `io.modelcontextprotocol/tasks` extension gets a task handle (`resultType: "task"`) for those four tools and for every tool whose budget is over a minute, and the task follows the operation to its end with no budget at all. `tasks/get` reads it (`working` with a status message, then `completed` with the result, or `failed` with a JSON-RPC error), `tasks/cancel` stops following (the operation itself is not undone — stop a run with `stop_deployment`), and `tasks/update` is acknowledged. Task ids are unguessable and bound to the caller who started them; tasks are rows in the database (`mcp_tasks`) and are kept for an hour after they finish. A restart or a leader change does not forget them: the process that takes the lease marks every task a lower term left `working` as `failed` (*control plane restarted*), so polling one always ends in a definite state.

### `subscriptions/listen`

One stream of change notifications. `resourceSubscriptions` watches resources (re-read every five seconds; `notifications/resources/updated` when one changes) and `taskIds` pushes `notifications/tasks` as a task moves. The acknowledgement says which of the requested filters are honoured: the tool, prompt and resource lists never change while the process runs, so `*ListChanged` are left out. The stream ends gracefully once there is nothing left to watch.

Not offered: logging, which 2026-07-28 deprecates.

## Authentication

| `auth_enabled` | Who gets in at `/mcp` |
|---|---|
| off (the default) | anyone who can reach the port. Nothing is asked, and none of the OAuth endpoints exist. |
| on | an OAuth access token issued for `/mcp`, and nothing else: not the browser's session, not a static token |

An access token opens `/mcp` and nothing else; it is not accepted on `/api/*`. A tool's request against the REST API is recognised as the same caller by a per-process secret that never leaves memory, never by passing the caller's credential on.

### OAuth 2.1, with sign-in on

This follows the [MCP authorization spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization). Spark Pulse is the authorization server for its own endpoint, and hands the sign-in itself to the OIDC provider the UI already uses, so it works with any provider. What a client does, and what the operator sees:

1. It calls `/mcp` and gets `401` with `WWW-Authenticate: Bearer resource_metadata="…/.well-known/oauth-protected-resource/mcp"`.
2. It reads that document (RFC 9728), then the authorization server's metadata at `/.well-known/oauth-authorization-server` (RFC 8414).
3. It identifies itself, with a [Client ID Metadata Document](https://datatracker.ietf.org/doc/draft-ietf-oauth-client-id-metadata-document/) (its client id is an HTTPS URL serving its metadata) or by registering at `/oauth/register` (RFC 7591).
4. It opens the browser at `/oauth/authorize` with PKCE (S256 only) and `resource=…/mcp` (RFC 8707). The operator signs in if they have not, and is asked whether the client may connect.
5. It redeems the code at `/oauth/token` for an access token (an hour) and a refresh token (thirty days, rotated on every use).

Every client signs in this way, including the stdio bridge, which listens on a loopback port for the code (any port on `127.0.0.1`, `localhost` or `[::1]` matches a registered loopback redirect, as RFC 8252 says).

Tokens are opaque and stored only as their SHA-256. An access token is accepted only for the resource it was issued for. A refresh token presented a second time revokes the whole grant, since somebody else holds a copy. The redirect carries `iss` (RFC 9207). Tokens can be revoked at `/oauth/revoke` (RFC 7009).

**Settings → Access → MCP → Connected clients** lists every client holding a grant, who approved it and when. Disconnect stops that user's tokens for that client at once. Managing grants is deliberately not an MCP tool.

The spec requires the authorization endpoints to be served over HTTPS, and a client is entitled to refuse an `http://` issuer that is not `localhost`. Serve Spark Pulse behind TLS when sign-in is on and clients connect from other machines. Behind a proxy that terminates TLS, set `external_url`. The issuer, the resource and every endpoint in the metadata are built from it, and a client compares them.

Registration is open to anybody who can reach the port, as the spec expects. It creates nothing usable until the operator approves the client. A registration is at most 16 KiB with up to ten redirect URIs, the table is capped at 1000, and a registered client nobody holds a live token for is forgotten after a day — which is also why the stdio bridge registers afresh at each sign-in. A metadata document is fetched only for a signed-in operator, over HTTPS, without following redirects, never from a literal private address, and at most 64 KiB.
