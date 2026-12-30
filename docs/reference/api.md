---
title: HTTP API
description: What the HTTP API accepts and answers, with a worked example of starting, asking and stopping a run.
---

Everything the app does, it does through this API: the browser has no privileged path that a script lacks. The app serves interactive docs of its own at `/docs` (Swagger) and `/redoc`. Base URL: `http://<host>:8100`.

## Calling it

- **Sign-in off** (the default): no credential. A request with no `Origin` header (curl, a script) passes the browser check. A request with a foreign `Origin` is refused ([the browser boundary](../architecture/overview.md)).
- **Sign-in on**: `/api/*` and `/sse/*` need the session cookie of a signed-in user and answer `401` without one. A script has no way to sign in, so with sign-in on use [MCP](mcp.md), which takes OAuth tokens. See [Authentication](../authentication.md).
- **Errors** are JSON, `{"detail": ...}`, with the status that says what happened. `detail` is a sentence, or an object when the caller can act on it: a blocked pre-flight is `409` with the report, a missing model is `400` with `detail.missing_model`.
- **Streams** (`/sse/*`, and the playground chat) are server-sent events.
- **Several control planes** ([HA](../guide/ha-runbook.md)): any replica answers; a standby proxies `/api`, `/sse`, `/mcp`, `/oauth`, `/auth` and `/agent` to the leader. A write a replica may not make answers `503` with `Retry-After` and `X-Spark-Pulse-Leader`. A library write (custom recipes and mods, registries, OCI installs) that reached only some of the shared kinds answers `409` with `partial: true` and the `pushed` and `failed` kinds: read the state before you repeat it.
- `GET /health` answers `{"status": "ok", "role": ...}`; `?role=leader` answers `503` on any replica but the leader, for a load balancer.

## Example: run a model

Tested against a simulation backend (`./scripts/run-backend.sh`). The playground is on by default; with `playground_enabled` off the ask step answers `409`. Replace the host and recipe with yours.

```bash
B=http://spark-01:8100
J='content-type: application/json'

# Start. A blocked pre-flight answers 409 with the report and starts nothing.
ID=$(curl -sf -X POST $B/api/deployments -H "$J" \
  -d '{"recipe_id": "bundled/qwen2.5-0.5b-instruct", "name": "demo"}' | jq -r .id)

# Wait until it is running, which means the engine reported ready.
until [ "$(curl -s $B/api/deployments/$ID | jq -r .phase)" = running ]; do
  curl -s $B/api/deployments/$ID | jq -e '.phase | IN("error","stopped")' >/dev/null && exit 1
  sleep 3
done

# Ask: one small request for the run's kind, and a verdict.
curl -s -X POST $B/api/playground/$ID/check | jq .verdict

# Ask your own question. The answer streams as server-sent events.
curl -sN -X POST $B/api/playground/$ID/chat -H "$J" \
  -d '{"messages": [{"role": "user", "content": "Say hello"}], "max_tokens": 64}'

# Stop. It only stops: the record stays, and asking again changes nothing.
curl -s -X DELETE $B/api/deployments/$ID | jq -c '{intent, noop, status}'

# Remove the record, stopping the containers first if they still run.
curl -s -X DELETE "$B/api/deployments/$ID?remove=true" | jq -c '{intent, sync}'
```

`phase` is the one state to read: `queued`, `pulling`, `starting`, `running`, `stopping`, `stopped`, `deleting`, `error` or `unknown`. `running` means readiness was observed. A client of your own talks to the engine's OpenAI-compatible API on the run's node and `port`; the playground route reaches it through the control plane.

## What to know about

**Runs.** `POST /api/deployments/plan` resolves a run (engine, image, model, mods, port, ranks, memory budget) and starts nothing; `POST /api/preflight/run` checks every node it would touch and answers `ready`, `slow` or `blocked`. `POST /api/deployments` runs the pre-flight itself: `409` when it blocks, `400` with `detail.missing_model` when the model, or a repository the recipe's `downloads` names, is not downloaded. A create that needs a download goes through `POST /api/scheduled-deploys`, which downloads what is missing and deploys when all of it is there. `DELETE /api/deployments/{id}` only stops: a run that has ended is left as it is (`"noop": true`), and `?remove=true` removes the record, stopping the containers first. `GET .../events` is the run's stored timeline, at most 1000 events and 30 days.

**Settings.** `PUT /api/settings` writes only the allowlist, and a nested block (`docker`, `memory`, `mod`, `doctor`, `models`, `image_registry`) is merged onto the stored one. To return a key to its default, name it in `unset`: `{"unset": ["docker.memory_limit_gb"]}`. A `null` is a value. See [Configuration](configuration.md#what-the-api-will-and-will-not-change). Secrets come back masked.

**Playground.** `/api/playground/{run_id}/...` talks to a running model through the control plane: `check` is one small request for the run's kind and a verdict, `chat` streams, and `embeddings`, `decision`, `image`, `speech` and `transcription` serve the other kinds. The routes answer `409` while `playground_enabled` is off, only for a run that is ready and of the kind the route is for, and `429` past eight requests in flight. Nothing sent or received is stored. See [Playground](../guide/playground.md).

**Assistant.** `POST /api/assistant/turn` takes `{run_id, conversation_id?, page?}` with `text`, or with `decision` (`{id, approve, always}`) to answer what was asked, or with neither to go on after a break. It streams server-sent events: `conversation` with the id, then `text`, `step`, `result`, `approval`, `error` and `done`. The conversation is kept on the server, so a turn never carries it. One turn runs in a conversation at a time. Every route answers `409` while `assistant_enabled` is off. See [The assistant](../guide/assistant.md).

**Benchmarks.** `POST /api/benchmarks` answers `409` while `benchmarking_enabled` is off, or while another benchmark measures the same run. Every read carries a `view` derived from the record: its kind, its state (`measuring`, `failed`, `nothing`, `measured`), the headline at a stated condition, the figures with their unit and which way is better, and the change against the previous benchmark of the same setup. `GET /api/benchmarks/{id}` adds the settings, the series for charts and every test. `POST /api/benchmarks/compare` takes `run_ids` and an optional `base_id`. See [Benchmarks](../guide/benchmarks.md).

**Models.** `POST /api/models/download` takes `{model, source?, revision?, allow_patterns?, node?}`; the same request again returns the running job, a different one is `409` naming it. `POST /api/models/{id}/sync` copies to nodes, verified before it is published. `DELETE /api/models/{id}?nodes=&revision=` removes here and on the nodes named, each answering for itself.

**Nodes.** The id of a node is minted by the server. `PATCH /api/nodes/{id}` renames, or sets `schedulable` (`false` keeps new runs off a node and answers `409` when it would leave none). `DELETE` forgets a node: its certificate no longer opens a session. `POST /api/nodes/join-tokens` mints a single-use token and the command that spends it, returned once; `preapproved` needs sign-in on. The join command fetches the agent from `GET /agent/bin?platform=` or `/agent/bundle?platform=`, each with its SHA-256 in a header and rate-limited per address; both answer without sign-in, because the node holds no credential yet.

**OCI collections.** `GET /api/oci/collections/{name}/state` says, per recipe: `not_installed`, `installed`, `update`, `local_edits` or `removed`. `POST /api/oci/collections/{name}/apply` takes `{recipes, version?, registry?, overwrite_local?}` and answers one result per recipe; a recipe with local edits is `skipped_local_edits` unless `overwrite_local`.

**Streams.** `GET /sse/metrics` is `GET /api/memory` every 5 s. `/sse/events/deployments` carries run events, including `deployment_sync` and `deployment_deleted`. `/sse/logs/{id}`, `/sse/models` and `/sse/images` stream a run's log, download jobs and image pulls.

Applying a mod is not an endpoint: a recipe names its mods and they are copied into each rank's container at deploy time.

## Every route

Generated from the app's OpenAPI schema by `scripts/generate-reference.py`. The last column is the [MCP tool](mcp.md) that makes the same request. Routes with no tool are listed [there](mcp.md#routes-without-a-tool).

<!-- generated:api-routes -->
### Runs

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/deployments` | Every run, reconciled against what the nodes are running. | `list_deployments` |
| `POST` | `/api/deployments` | Start a run: pre-flight first, then the run is recorded and the nodes converge on it. | `create_deployment` |
| `POST` | `/api/deployments/plan` | Resolve a deployment without starting it: the UI's Deploy preview. | `plan_deployment` |
| `POST` | `/api/deployments/placement` | Where a run that names no node would go, and why: the picker's line. |  |
| `POST` | `/api/deployments/plan/kubernetes` | The same run rendered as Kubernetes manifests. Never applied. | `plan_kubernetes` |
| `DELETE` | `/api/deployments/{deployment_id}` | Stop a run, or with `?remove=true` remove its record. | `stop_deployment` |
| `GET` | `/api/deployments/{deployment_id}` | One run, with its live phase. | `get_deployment` |
| `GET` | `/api/deployments/{deployment_id}/logs` | The tail of a run's log, `lines` long. | `get_deployment_logs` |
| `GET` | `/api/deployments/{deployment_id}/events` | This run's own timeline, newest first. | `get_deployment_events` |
| `GET` | `/api/deployments/{deployment_id}/metrics` | The engine's own metrics for this deployment, as a bounded window. | `get_deployment_metrics` |
| `GET` | `/api/scheduled-deploys` | Every scheduled run, or only the active ones. | `list_scheduled_deploys` |
| `POST` | `/api/scheduled-deploys` | Start the downloads a run is missing, and deploy this request after them. | `schedule_deployment` |
| `GET` | `/api/scheduled-deploys/{entry_id}` | One entry by id, so a caller holding one can follow it without the list. | `get_scheduled_deploy` |
| `DELETE` | `/api/scheduled-deploys/{entry_id}` | Call it off. By default the download goes too — see `tools`. | `cancel_scheduled_deploy` |

### Pre-flight

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `POST` | `/api/preflight/run` | Check every node the deployment would touch, and report the verdict. | `run_preflight` |

### Playground

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/playground/runs` | Runs that are ready, named by model, node and kind, for the picker. |  |
| `POST` | `/api/playground/{run_id}/check` | Check this model: one small, safe request for the run's kind, and a verdict. | `check_model` |
| `POST` | `/api/playground/{run_id}/chat` | A chat answer, streamed through as the engine sends it (server-sent events). |  |
| `POST` | `/api/playground/{run_id}/embeddings` | Embed one or two texts: dimensions, a preview, and the similarity of two. |  |
| `POST` | `/api/playground/{run_id}/decision` | Ask typed questions about a state; each answer as probabilities. |  |
| `POST` | `/api/playground/{run_id}/image` | One picture from a prompt, as base64 with its facts. |  |
| `GET` | `/api/playground/{run_id}/voices` | The voices a speech run lists; empty when it lists none. |  |
| `POST` | `/api/playground/{run_id}/speech` | Speak a text: a WAV as base64 with its length. |  |
| `POST` | `/api/playground/{run_id}/transcription` | Transcribe an uploaded recording (at most 25 MB; the size is checked before the upload is read whole). |  |

### Benchmarks

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/benchmarks` | Return all benchmarks sorted by date descending, each with its `view`. | `list_benchmarks` |
| `POST` | `/api/benchmarks` | Start a new benchmark. Returns immediately with status='running'. | `run_benchmark` |
| `GET` | `/api/benchmarks/latest-by-recipe` | Return the latest benchmark that measured something, for each recipe. | `latest_benchmarks_by_recipe` |
| `GET` | `/api/benchmarks/recipe/{recipe_id}/latest` | Return the latest benchmark of a recipe that measured something. | `list_recipe_benchmarks` |
| `GET` | `/api/benchmarks/recipe/{recipe_id}` | Return all benchmarks for a specific recipe. | `list_recipe_benchmarks` |
| `GET` | `/api/benchmarks/{benchmark_id}` | Return a single benchmark by ID, with the view a detail page reads. | `get_benchmark` |
| `DELETE` | `/api/benchmarks/{benchmark_id}` | Remove one benchmark result. 404 when there is none, 409 while it runs. | `delete_benchmark` |
| `POST` | `/api/benchmarks/compare` | Compare multiple benchmark runs against each other. | `compare_benchmarks` |

### Recipes

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/recipes/{recipe_id}` | One recipe, resolved, with its source and the engine it runs on. | `get_recipe` |
| `GET` | `/api/recipes` | Every recipe, each with `fit`: whether it runs on this fleet. | `list_recipes` |

### Custom recipes and mods

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `POST` | `/api/custom-files/recipes/validate` | Validate a recipe YAML without saving it. | `validate_recipe` |
| `GET` | `/api/custom-files/recipes/list` | List all custom recipes. | `list_custom_recipes` |
| `GET` | `/api/custom-files/recipes/{recipe_id}` | Get YAML content of a custom recipe. | `get_custom_recipe` |
| `PUT` | `/api/custom-files/recipes/{recipe_id}` | Save/update a custom recipe's YAML content. | `save_custom_recipe` |
| `DELETE` | `/api/custom-files/recipes/{recipe_id}` | Delete a custom recipe. | `delete_custom_recipe` |
| `POST` | `/api/custom-files/recipes/upload` | Upload a recipe YAML file. |  |
| `GET` | `/api/custom-files/mods/list` | List all custom mods. | `list_custom_mods` |
| `GET` | `/api/custom-files/mods/{mod_id}` | Get all files from a custom mod. | `get_custom_mod` |
| `PUT` | `/api/custom-files/mods/{mod_id}` | Save files for a custom mod. | `save_custom_mod` |
| `DELETE` | `/api/custom-files/mods/{mod_id}` | Delete a custom mod. | `delete_custom_mod` |
| `POST` | `/api/custom-files/mods/upload` | Upload a custom mod as a ZIP. |  |

### Recipe customizations

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/recipes/customize/{recipe_id}` | Get current customizations for a recipe. | `get_recipe_customization` |
| `PUT` | `/api/recipes/customize/{recipe_id}` | Save customizations for a recipe. | `save_recipe_customization` |
| `DELETE` | `/api/recipes/customize/{recipe_id}` | Remove all customizations for a recipe, reverting to original YAML. | `delete_recipe_customization` |

### Mods

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/mods` | Every mod, bundled or installed. | `list_mods` |
| `GET` | `/api/mods/{mod_id}` | One mod, with its files. | `get_mod` |

### Engines

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/engines` | Every engine the configured indexes publish (simulation: its fixed index). | `list_engines` |
| `POST` | `/api/engines/refresh` | Re-fetch every configured engine index. | `refresh_engines` |
| `POST` | `/api/engines/render` | Render the per-rank launch scripts for a recipe — the dry-run primitive. | `render_launch` |
| `GET` | `/api/engines/{engine}/{variant}` | One engine variant's spec. | `get_engine` |
| `GET` | `/api/engines/{engine}` | One engine's spec, its default variant. | `get_engine` |

### Models

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/models/sources` | The configured model sources. | `list_model_sources` |
| `PUT` | `/api/models/sources` | Replace the configured model sources. | `set_model_sources` |
| `POST` | `/api/models/download` | Start a snapshot download, or answer about the one already running. | `download_model` |
| `GET` | `/api/models/downloads` | Every model download job, running or finished. | `model_download_status` |
| `GET` | `/api/models/downloads/{job_id}` | One model download job. | `model_download_status` |
| `POST` | `/api/models/downloads/{job_id}/cancel` | Cancel a running model download. | `cancel_model_download` |
| `GET` | `/api/models` | The models in the control node's cache. | `list_models` |
| `POST` | `/api/models/{model_id}/sync` | Replicate a model's cache entry to nodes, verified before publishing. | `sync_model` |
| `GET` | `/api/models/{model_id}/verify` | Verify the control node's own copy: absent, partial or verified. | `verify_model` |
| `GET` | `/api/models/{model_id}/presence` | Per node: absent, partial or verified — with what is missing if partial. | `get_model_presence` |
| `GET` | `/api/models/{model_id}` | One cached model, with its config summary and revisions. | `get_model` |
| `DELETE` | `/api/models/{model_id}` | Remove a cached model, here and on whichever nodes were named. | `delete_model` |

### Images

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `POST` | `/api/images/pull` | Start pulling an image on the control node, or on the nodes named. | `pull_image` |
| `GET` | `/api/images/pulls` | Every image pull job, running or finished. | `image_pull_status` |
| `GET` | `/api/images/pulls/{job_id}` | One image pull job. | `image_pull_status` |
| `POST` | `/api/images/pulls/{job_id}/cancel` | Cancel a running image pull. | `cancel_image_pull` |
| `GET` | `/api/images/registry` | Where nodes pull from, in which mode, and whether it is up. | `get_image_registry` |
| `POST` | `/api/images/registry/start` | Start the registry on the control node. Idempotent. | `start_image_registry` |
| `POST` | `/api/images/registry/stop` | Stop the registry on the control node. Idempotent. | `stop_image_registry` |
| `POST` | `/api/images/registry/seed` | Copy an image into the local registry, digest preserved and verified. | `seed_image_registry` |
| `POST` | `/api/images/sync` | Copy an image to the nodes named. | `sync_image` |
| `GET` | `/api/images/presence` | Whether each node holds an image, by reference. | `get_image_presence` |
| `GET` | `/api/images` | The images held on the control node. | `list_images` |
| `DELETE` | `/api/images` | Delete an image here, and on any nodes named. | `delete_image` |

### Engine caches

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/cache` | The engine caches on every node, with their sizes. | `list_cache` |
| `POST` | `/api/cache/clean` | Empty one named cache on one node. | `clean_cache` |
| `POST` | `/api/cache/clean-all` | Empty every engine cache on one node. | `clean_all_caches` |

### Nodes

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/nodes/discover` | Browse the LAN for peers over mDNS. | `discover_nodes` |
| `GET` | `/api/nodes/diagnostics` | Findings about the cluster's identity and networking, with remedies. | `get_node_diagnostics` |
| `POST` | `/api/nodes/join-tokens` | Mint a single-use join token and the command that spends it. |  |
| `DELETE` | `/api/nodes/join-tokens/{token_id}` | End a join token that nobody has used yet. |  |
| `GET` | `/api/nodes` | Every registered node, control plane first. | `list_nodes` |
| `POST` | `/api/nodes` | Register a node. The id is minted here and is not a client's to choose. | `add_node` |
| `GET` | `/api/nodes/{node_id}` | One node by its minted id. | `get_node` |
| `PATCH` | `/api/nodes/{node_id}` | Change a node's editable fields. | `update_node` |
| `DELETE` | `/api/nodes/{node_id}` | Forget a node. | `remove_node` |
| `GET` | `/api/nodes/{node_id}/host-key` | The SSH host key the node offers, for the operator to confirm. | `get_node_host_key` |
| `GET` | `/api/nodes/{node_id}/signals` | Memory pressure on one node: PSI and the reclaim counters. | `get_node_signals` |
| `GET` | `/api/nodes/{node_id}/events` | What the node's host reported, newest first: Xid, OOM kills, stalls. | `get_node_events` |
| `GET` | `/api/nodes/{node_id}/health` | What the health sweep last found on a node: the doctor's light checks, read through the node's agent on an interval, nothing repaired. | `get_node_health` |
| `GET` | `/api/nodes/{node_id}/helper` | The node's privileged helper, one reading per unit. | `get_node_helper` |
| `POST` | `/api/nodes/{node_id}/install` | Install, enrol and start the agent on a registered node. | `install_node_agent` |
| `POST` | `/api/nodes/{node_id}/gpu-wired-limit` | Set how much of a Mac's memory its GPU may keep (`iogpu.wired_limit_mb`). | `set_gpu_wired_limit` |
| `GET` | `/api/nodes/{node_id}/gpu-clock-limit` | The graphics clock limit a node's helper holds, and what it can be set to. | `get_gpu_clock_limit` |
| `POST` | `/api/nodes/{node_id}/gpu-clock-limit` | Limit a GB10's graphics clock, or take the limit away with 0. | `set_gpu_clock_limit` |
| `POST` | `/api/nodes/{node_id}/memory/tidy` | Drop the page cache and compact free memory on one node, now. | `tidy_node_memory` |
| `POST` | `/api/nodes/{node_id}/helper/install` | Install or reinstall the privileged helper on a node over SSH. |  |
| `POST` | `/api/nodes/{node_id}/update` | Update a node's agent over its own stream — no SSH. | `update_node_agent` |
| `POST` | `/api/nodes/{node_id}/outbound-probe` | Check now whether the node reaches the Hugging Face Hub and its registries. | `probe_node_outbound` |
| `GET` | `/api/nodes/{node_id}/doctor` | Why is this node not working, read-only. Never changes anything. | `diagnose_node` |
| `POST` | `/api/nodes/{node_id}/doctor` | Diagnose, repair what is safely repairable, and check again. | `treat_node` |
| `GET` | `/api/nodes/{node_id}/doctor/history` | What the doctor found and did on a node, kept, newest first. | `get_node_doctor_history` |
| `POST` | `/api/nodes/{node_id}/admit` | Admit a node that joined with a token and is awaiting approval. |  |
| `POST` | `/api/nodes/{node_id}/deny` | Refuse a node that joined with a token. |  |
| `GET` | `/api/trials` | Trials, newest first, of one node when `node_id` is given. | `list_setting_trials` |
| `POST` | `/api/trials` | Measure `setting` at `value` against what the node has, on a serving run. | `start_setting_trial` |
| `GET` | `/api/trials/runs` | The runs on a node that a trial can measure: serving, chat, on that node. | `list_trial_runs` |
| `GET` | `/api/trials/{trial_id}` | One trial: its legs (each an ordinary benchmark), the verdict in speed, temperature and power, and whether the setting was put back. | `get_setting_trial` |
| `POST` | `/api/trials/{trial_id}/cancel` | Stop a trial now and put the setting back as it was. | `cancel_setting_trial` |
| `POST` | `/api/trials/{trial_id}/keep` | After a completed trial: record, on the server, that the tried value stays. | `keep_setting_trial` |
| `POST` | `/api/trials/{trial_id}/stop-restoring` | Stop trying to put a setting back. Whatever is still owed is dropped, with a note naming what each node may still hold and how to clear it, and the node and run are free for another measurement. | `stop_restoring_setting_trial` |
| `POST` | `/api/trials/{trial_id}/apply` | After a measurement that could not tell (too much other traffic, or a figure missing): set the tried value on every node anyway. | `apply_setting_trial_anyway` |
| `POST` | `/api/trials/{trial_id}/undo` | After a completed trial: put each node back as it was, where it still holds what the trial set. | `undo_setting_trial` |

### Fabric

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/fabric` | Every node's fabric as its agent last reported it, and the plan. | `get_fabric` |
| `POST` | `/api/fabric/apply` | Apply the plan on the proposed nodes through each node's own agent. | `apply_fabric` |

### Discovery

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `POST` | `/api/discovery` | Run network discovery and return detected + recommended changes. | `run_discovery` |
| `GET` | `/api/discovery/validation` | Run and return network health validation. | `get_discovery_validation` |

### Memory and GPU

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/memory` | One memory and GPU block per registered node, control plane first. | `get_memory` |
| `GET` | `/api/memory/history` | GPU use, temperature, power and memory of every node over the last hour. | `get_usage_history` |
| `DELETE` | `/api/memory/processes/{pid}` | End one GPU process, on whichever node holds it. | `kill_gpu_process` |

### OCI collections

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/oci/registries` | List all configured registries with connectivity status. | `list_oci_registries` |
| `POST` | `/api/oci/registries` | Add a new registry. | `add_oci_registry` |
| `PUT` | `/api/oci/registries/{name}` | Update an existing registry. | `update_oci_registry` |
| `DELETE` | `/api/oci/registries/{name}` | Remove a registry. | `delete_oci_registry` |
| `GET` | `/api/oci/registries/{name}/test-connection` | Test connectivity to a registry. | `test_oci_registry` |
| `GET` | `/api/oci/registries/{name}/versions` | Get available version tags for a registry. | `list_oci_registry_versions` |
| `GET` | `/api/oci/collections` | List available recipe collections from one or more registries. | `list_oci_collections` |
| `GET` | `/api/oci/collections/{name}/recipes` | List individual recipes in a collection. | `list_collection_recipes` |
| `GET` | `/api/oci/collections/{name}/state` | A collection's newest version, and each recipe's one state in it. | `get_collection_state` |
| `POST` | `/api/oci/collections/{name}/apply` | Install or update the named recipes of a collection, one result each. | `apply_collection` |
| `POST` | `/api/oci/install` | Install a recipe collection from an OCI registry. | `install_collection` |
| `POST` | `/api/oci/recipes/install` | Install a single recipe from a collection. | `install_oci_recipe` |
| `POST` | `/api/oci/recipes/update/{recipe_name}` | Update an existing OCI-installed recipe. | `update_oci_recipe` |
| `DELETE` | `/api/oci/recipes/{recipe_name}` | Uninstall an OCI-installed recipe. | `uninstall_oci_recipe` |
| `GET` | `/api/oci/check` | Check for available updates for installed OCI recipes. | `check_oci_updates` |
| `POST` | `/api/oci/update` | Apply pending updates. | `apply_oci_updates` |
| `GET` | `/api/oci/recipes/meta` | List all installed OCI recipes with their metadata. | `list_oci_recipe_meta` |
| `GET` | `/api/oci/recipes/meta/{recipe_name}` | Get metadata for a specific OCI-installed recipe. | `get_oci_recipe_meta` |
| `GET` | `/api/oci/auto-update/settings` | Get auto-update configuration. | `get_oci_auto_update` |
| `PUT` | `/api/oci/auto-update/settings` | Update auto-update configuration. | `set_oci_auto_update` |
| `POST` | `/api/oci/auto-update/run` | Run the recipe auto-update once, whether or not the switch is on. | `run_oci_auto_update` |
| `POST` | `/api/oci/cache/clear` | Clear OCI meta cache. Optionally clear a specific cache entry. | `clear_oci_cache` |
| `POST` | `/api/oci/background/start` | Start the background update checker. |  |
| `POST` | `/api/oci/background/stop` | Stop the background update checker. |  |

### Settings and secrets

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/settings` | Every setting: the editable ones, the environment block and the derived cluster block. | `get_settings` |
| `PUT` | `/api/settings` | Change editable settings; `unset` lists keys to return to their default. | `update_settings` |
| `GET` | `/api/settings/secrets` | Return masked secret values — never exposes the raw token. | `get_secrets` |
| `PUT` | `/api/settings/secrets` | Persist one or more secrets to the local secrets file (chmod 600). | `set_secret` |
| `DELETE` | `/api/settings/secrets/{key}` | Remove one secret. | `delete_secret` |

### Upgrades

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/update` | The running version and the newest release on PyPI. | `get_update` |
| `GET` | `/api/update/upgrade` | Whether the control plane can upgrade itself, and its last attempt. | `get_upgrade` |
| `POST` | `/api/update/upgrade` | Back up, install the newest release, and restart on it. |  |

### Features

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/config` | Return the current application configuration to the frontend. | `get_config` |

### MCP sign-in grants

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/api/oauth/grants` | The MCP clients that hold a live grant, for Settings → Access. |  |
| `DELETE` | `/api/oauth/grants/{client_id}` | Disconnect a client: every token it holds stops working at once. |  |

### Sign-in

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/auth/login` | Redirect to OIDC provider login page. |  |
| `GET` | `/auth/callback` | Exchange authorization code for tokens. |  |
| `POST` | `/auth/logout` | Invalidate current token and clear cookie. |  |
| `GET` | `/auth/me` | Get current user info. |  |

### Agent downloads

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/agent/bundle` | The packaged agent bundle for one target, with its SHA-256 in a header. |  |
| `GET` | `/agent/bin` | The packaged agent binary for one target, with its SHA-256 in a header. |  |

### Streams

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/sse/metrics` | Stream memory metrics via SSE. |  |
| `GET` | `/sse/logs/{deployment_id}` | Stream deployment logs via SSE. |  |
| `GET` | `/sse/models` | Stream model download progress via SSE. |  |
| `GET` | `/sse/images` | Stream engine image pull progress via SSE. |  |
| `GET` | `/sse/events/deployments` | Stream deployment lifecycle events via SSE. |  |

### Service

| Method | Path | What it does | MCP tool |
|---|---|---|---|
| `GET` | `/health` | Liveness and role; `?role=leader` answers 503 on a standby. |  |
| `GET` | `/version` | The running version. |  |
| `GET` | `/api/mcp/tools` | The MCP tool catalogue, for the Settings page. |  |
<!-- /generated:api-routes -->
