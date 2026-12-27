# HTTP API

Everything the UI does, it does through this API — there is no privileged path the browser has and a script does not. Interactive docs are served by the app itself at **`/docs`** (Swagger) and **`/redoc`**; this page is the map.

Base URL: `http://<host>:8100`.

## Deployments

| | |
|---|---|
| `GET /api/deployments` | Every deployment, reconciled against what the nodes are running. Each record carries one `phase`, with `phase_verified` and `phase_reason`. |
| `POST /api/deployments/plan` | Dry run: resolve engine, image, model, mods, port, ranks and the memory budget. Starts nothing. |
| `POST /api/deployments/plan/kubernetes` | The same run rendered as Kubernetes manifests, with the findings the intent could not answer. Renders only. |
| `POST /api/preflight/run` | Check every node the run would touch: `ready`, `slow` or `blocked`, with each check. |
| `POST /api/deployments` | Create. Runs the pre-flight first; `409` with the report when it blocks, `400` with `detail.missing_model` when the model, or a repository the recipe's `downloads` names, is not downloaded. |
| `GET /api/deployments/{id}` | One deployment, with live status. |
| `DELETE /api/deployments/{id}` | Stops the run; a run that has ended is left as it is (`"noop": true`). `?remove=true` clears the record instead, stopping the containers first. Records the intent and returns `{"accepted": true, "sync": "in_progress"⎮"deleting", "intent": "stop"⎮"delete", "noop": false}`. |
| `GET /api/deployments/{id}/logs?lines=` | Tail of the log. |
| `GET /api/deployments/{id}/events?limit=&before=` | The run's stored timeline, newest first, with `total`. At most 1000 events per run, none older than 30 days. |
| `GET /api/deployments/{id}/metrics` | The engine's own metrics window, plus `available` / `reason` / `detail`. |
| `GET/POST /api/scheduled-deploys` · `GET/DELETE /api/scheduled-deploys/{id}` | A create that needs a download: it starts the download of the model and of each missing repository the recipe's `downloads` names, and deploys when all of them finish. |
| *Library writes* (custom recipes and mods, registries, OCI installs) | In HA a change that reached only some of the shared kinds answers `409` with `partial: true` and the `pushed` and `failed` kinds. It is not "already running": read the state before repeating the write. |

## Nodes

| | |
|---|---|
| `GET /api/nodes` · `GET /api/nodes/{id}` | The registry, with each node's agent facts, currency and `outbound` reading. |
| `POST /api/nodes` | Add one. The id is minted server-side and is never sent by the client. |
| `PATCH /api/nodes/{id}` · `DELETE /api/nodes/{id}` | Rename, forget (the node's identity ends with its row: its certificate no longer opens a session or renews, and a live session is closed), or set `schedulable` (a boolean; `false` keeps new runs off a node, the taint of a dedicated control node; runs already there are untouched, and 409 when it would leave no schedulable node). |
| `POST /api/nodes/join-tokens` | `{name, ttl_seconds?, preapproved?, sudoers?, helper?}`: a single-use join token and the command that spends it on the node, returned once. `preapproved` needs sign-in on. |
| `DELETE /api/nodes/join-tokens/{token_id}` | Revoke a token nobody has used. |
| `POST /api/nodes/{id}/admit` · `POST /api/nodes/{id}/deny` | Approve or refuse a node that joined with a token and is awaiting approval. |
| `GET /api/nodes/{id}/host-key?port=` | The SSH host key the node offers, for the operator to confirm before an install over SSH. |
| `POST /api/nodes/{id}/install` | Install, enrol and start the agent over SSH. |
| `POST /api/nodes/{id}/update` | Update the agent over its own stream. Never the control node. |
| `POST /api/nodes/{id}/outbound-probe` | Check now whether the node reaches the Hub and the image registries. |
| `GET /api/nodes/{id}/signals?window=&since=` | Memory pressure: PSI and the reclaim counters, up to an hour, in memory only. |
| `GET /api/nodes/{id}/events?limit=&before_id=&kind=&q=` | What the node's host reported, newest first: Xid, OOM kills, stalls. `q` keeps the events holding every one of its words; `total` and `offset` count what is kept. Kept, at most 1000 per node and 30 days. `sources` says which watchers are running. |
| `GET /api/nodes/{id}/helper` | The privileged helper, one reading per unit (`serve`, `actions`): state, version, currency and update mode. |
| `GET /api/nodes/{id}/health` | What the health sweep last found: the doctor's light checks, nothing repaired. `stale` when the node could not be asked. |
| `GET /api/nodes/{id}/doctor` | Diagnose, read-only. |
| `POST /api/nodes/{id}/doctor` | Repair the `fixable-here` findings (through the helper, over SSH with sudo, or as the line to run) and check again. `apply`/`restore` name node clean-ups and known fixes; `force` lets a Docker restart go ahead. |
| `GET /api/nodes/{id}/doctor/history?limit=&before_seq=` | What the doctor found and did, kept, newest first. |
| `GET /api/nodes/discover` | Peers found over mDNS — offered, never required. |
| `GET /api/nodes/diagnostics` | Findings about identity and networking, each with its remedy. |
| `GET /api/fabric?override=` · `POST /api/fabric/apply` | Every node's ConnectX fabric and the plan; apply it through each node's agent. |
| `POST /api/discovery` · `GET /api/discovery/validation` | Network discovery and its health check. |

The join command fetches the agent from `GET /agent/bin?platform=` (the bundle is `/agent/bundle?platform=`), each with its SHA-256 in a header and rate-limited per address. Both answer without sign-in: the node holds no credential yet.

## Monitoring

| | |
|---|---|
| `GET /api/memory` | `{"nodes": [...]}` — one block per registered node, control plane first. |
| `GET /api/memory/history?window=&since=&node_id=` | GPU use, temperature, power, memory and fabric traffic per node, up to an hour, in memory only. |
| `DELETE /api/memory/processes/{pid}?node=&force=` | End a GPU process on the node that has it. |
| `GET /sse/metrics` | The same answer, streamed every 5s. |
| `GET /sse/events/deployments` | Deployment events, including `deployment_sync` and `deployment_deleted`. |
| `GET /sse/logs/{id}` · `GET /sse/models` · `GET /sse/images` | A run's log, download jobs and image pulls, streamed. |

## Models

| | |
|---|---|
| `GET /api/models` | The catalogue. |
| `GET /api/models/{id}` | One model, with config summary and revisions. |
| `POST /api/models/download` | `{model, source?, revision?, allow_patterns?, node?}`. The same request again returns the running job; a different one is `409` naming it. |
| `GET /api/models/downloads` · `GET /api/models/downloads/{job}` · `POST /api/models/downloads/{job}/cancel` | Download jobs. |
| `GET /api/models/{id}/verify?revision=&deep=` | This node's copy: absent, partial or verified. |
| `GET /api/models/{id}/presence?nodes=a,b&deep=` | The same verdict per node. |
| `POST /api/models/{id}/sync` | `{nodes, revision?, deep?, force?}`: copy to nodes, verified before it is published. |
| `DELETE /api/models/{id}?nodes=a,b&revision=` | Remove here and on the nodes named; each answers for itself. |
| `GET /api/models/sources` · `PUT /api/models/sources` | Where models come from. |

## Engines and images

| | |
|---|---|
| `GET /api/engines` | Every engine, its spec and whether its image is available. |
| `GET /api/engines/{engine}` · `GET /api/engines/{engine}/{variant}` | One engine, or one spec in full. |
| `POST /api/engines/refresh` | Re-read the engine indexes. |
| `POST /api/engines/render` | Render the launch command for a plan. |
| `GET /api/images` · `DELETE /api/images?ref=&nodes=` | Image inventory; remove one here and on the nodes named. |
| `POST /api/images/pull` · `GET /api/images/pulls` · `GET /api/images/pulls/{job}` · `POST /api/images/pulls/{job}/cancel` | Pull jobs. |
| `GET /api/images/presence?ref=&nodes=` · `POST /api/images/sync` | Which nodes hold an image; copy it to nodes through the registry. |
| `GET /api/images/registry` · `POST /api/images/registry/start⎮stop⎮seed` | The image registry: where it runs, starting and stopping it, seeding an image with its digest kept. |

## Recipes and mods

| | |
|---|---|
| `GET /api/recipes` · `GET /api/recipes/{id}` | The catalogue, each recipe with its `fit` for this fleet. |
| `GET/PUT/DELETE /api/recipes/customize/{id}` | Saved parameter overrides. |
| `/api/custom-files/recipes⎮mods`: `GET …/list`, `GET/PUT/DELETE …/{id}`, `POST …/upload` | Your own recipe and mod files. `POST /api/custom-files/recipes/validate` checks a recipe without saving it. |
| `GET /api/mods` · `GET /api/mods/{id}` | List and read a mod. |

Applying a mod is not an endpoint: a recipe names its mods and they are copied into each rank's container at deploy time.

## OCI recipe collections

`/api/oci/registries` (and `/{name}`, `/{name}/test-connection`, `/{name}/versions`), `/api/oci/collections` (and `/{name}/recipes`), `/api/oci/install`, `/api/oci/recipes/install`, `/api/oci/recipes/update/{name}`, `DELETE /api/oci/recipes/{name}`, `/api/oci/recipes/meta`, `/api/oci/check`, `/api/oci/update`, `/api/oci/auto-update/settings` and `/run`, `/api/oci/cache/clear`, `/api/oci/background/start⎮stop`.

| | |
|---|---|
| `GET /api/oci/collections/{name}/state?registry=` | The newest version, and each recipe's one state in it: `not_installed`, `installed`, `update`, `local_edits`, or `removed` (installed from this collection, no longer in it). A listed recipe is matched to an installed one by identity — its slug, the sidecar's `display_name`, or a former stem — and `update` means its content digest in the newest version differs from the one recorded at install. |
| `POST /api/oci/collections/{name}/apply` | `{recipes, version?, registry?, overwrite_local?}` — install or update those recipes from one pull, with a result per recipe. A recipe with local edits is `skipped_local_edits` unless `overwrite_local`. |

## Benchmarks

`GET/POST /api/benchmarks`, `GET/DELETE /api/benchmarks/{id}`, `GET /api/benchmarks/latest-by-recipe`, `GET /api/benchmarks/recipe/{recipe_id}` (and `/latest`), `POST /api/benchmarks/compare`. Every read carries a `view` the server derived from the record: its kind, state (`measuring`, `failed`, `nothing`, `measured`), headline at a stated condition, figures with their unit and which way is better, and the change against the previous benchmark of the same setup; `GET /api/benchmarks/{id}` adds the settings, the series for charts and every test. `POST /api/benchmarks/compare` takes `run_ids` and an optional `base_id` and answers figures grouped, with the percent and a better/worse/same/neutral verdict for each, and what the settings differed in; `409` for different kinds or one that measured nothing. A chat run is driven by llama-benchy; other kinds are timed over their own API. A start answers `409` with benchmarking off, or for a kind with no driver.

## Settings, config and health

| | |
|---|---|
| `GET /api/config` | What the frontend needs at startup to gate features. |
| `GET /api/settings` · `PUT /api/settings` | Read everything; write only the allowlist. |
| `GET/PUT /api/settings/secrets` · `DELETE /api/settings/secrets/{key}` | Secrets, only ever returned masked. |
| `GET /api/cache` · `POST /api/cache/clean` · `POST /api/cache/clean-all` | The engine caches, per node; clean one (`{node, name}`) or all of a node's (`{node}`). |
| `GET /api/oauth/grants` · `DELETE /api/oauth/grants/{client_id}` | MCP clients holding a grant; disconnect one. |
| `GET /api/mcp/tools` | The MCP catalogue, for the Settings page. |
| `GET /auth/login` · `GET /auth/callback` · `POST /auth/logout` · `GET /auth/me` | The OIDC sign-in. |
| `GET /health?role=` · `GET /version` | Liveness and build. `/health` reports this replica's `role`; `?role=leader` answers `503` anywhere but the leader. |

In HA mode a standby proxies `/api`, `/sse`, `/mcp`, `/oauth`, `/auth` and `/agent` to the leader, and a write a replica may not make answers `503` with `Retry-After` and `X-Spark-Pulse-Leader`. See [Control plane HA](../architecture/control-plane-ha.md).

## Calling it from a script

```bash
# Plan without deploying
curl -s localhost:8100/api/deployments/plan \
  -H 'content-type: application/json' \
  -d '{"recipe_id": "bundled/qwen3.8-27b"}' | jq .

# Deploy
curl -s localhost:8100/api/deployments \
  -H 'content-type: application/json' \
  -d '{"recipe_id": "bundled/qwen3.8-27b", "name": "qwen"}' | jq .

# Stop it (asking again changes nothing), then clear the record
curl -s -X DELETE localhost:8100/api/deployments/<id>
curl -s -X DELETE 'localhost:8100/api/deployments/<id>?remove=true'
```

A request with no `Origin` header — curl, a script, an MCP client — is not a browser and passes the CSRF check. A request carrying a *foreign* `Origin` is refused. See [the browser boundary](../architecture/overview.md).
