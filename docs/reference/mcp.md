# MCP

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
  M -->|"in-process ASGI"| R["the app's own REST API"]
  R --> T["tools/*"]
```

Every tool is one request against the app's own REST API, made in-process. A path argument cannot leave its route: a slash in a one-segment placeholder, a `.` or `..` segment and an encoded separator are refused before any request is made. So MCP behaviour *is* REST behaviour. There is no second implementation to drift, and a fix to an endpoint is a fix to the tool. `spark_pulse/mcp_tools.py` holds the catalogue, one row per tool naming its route, and `tests/test_mcp.py` holds that catalogue to the router. Every REST route must have a tool or a stated reason not to. The exclusions are few: the two multipart uploads, whose tools take the content directly; the OCI updater's start/stop, which `set_oci_auto_update` governs; minting and revoking join tokens and admitting or denying a joined node, which are the operator's approval; managing OAuth grants, which is the operator's too; and the Settings page's copy of the catalogue.

**Errors the model can act on.** A refusal from the REST API comes back as a tool result with `isError: true`, carrying the endpoint's own status and `detail`, for example a blocked pre-flight with every failed check, or `missing_model` with the model to fetch. Bad arguments come back the same way, naming the argument. Only an unknown tool or a malformed request is a JSON-RPC error.

**Long calls.** Each tool has a time budget: one minute for most, up to fifteen for image and model transfers. A call that outlives its budget is *not* cancelled: a deploy or an agent install cut off halfway would leave nodes in a state nobody asked for. The tool answers that the call is still running, and the model reads the outcome with the matching list or get tool. Two things make that better for a client that can use them; see [Progress](#progress) and [Tasks](#tasks).

**Annotations.** Every tool carries `readOnlyHint`, `destructiveHint`, `idempotentHint` and `openWorldHint`, so a client can auto-approve the reads and ask before a stop, a delete or a fabric change.

## The tools

| Area | Tools |
|---|---|
| Control plane | `get_config`, `get_settings`, `update_settings`, `get_secrets`, `set_secret`, `delete_secret` |
| Recipes | `list_recipes`, `get_recipe`, `validate_recipe`, `list_custom_recipes`, `get_custom_recipe`, `save_custom_recipe`, `delete_custom_recipe`, `get_recipe_customization`, `save_recipe_customization`, `delete_recipe_customization` |
| Mods | `list_mods`, `get_mod`, `list_custom_mods`, `get_custom_mod`, `save_custom_mod`, `delete_custom_mod` |
| OCI collections | `list_oci_registries`, `add_oci_registry`, `update_oci_registry`, `delete_oci_registry`, `test_oci_registry`, `list_oci_registry_versions`, `list_oci_collections`, `list_collection_recipes`, `get_collection_state`, `apply_collection`, `install_collection`, `install_oci_recipe`, `update_oci_recipe`, `uninstall_oci_recipe`, `check_oci_updates`, `apply_oci_updates`, `list_oci_recipe_meta`, `get_oci_recipe_meta`, `get_oci_auto_update`, `set_oci_auto_update`, `run_oci_auto_update`, `clear_oci_cache` |
| Engines | `list_engines`, `get_engine`, `refresh_engines`, `render_launch` |
| Runs | `list_deployments`, `get_deployment`, `plan_deployment`, `plan_kubernetes`, `run_preflight`, `create_deployment`, `stop_deployment`, `remove_deployment`, `get_deployment_logs`, `get_deployment_events`, `get_deployment_metrics`, `list_scheduled_deploys`, `get_scheduled_deploy`, `schedule_deployment`, `cancel_scheduled_deploy` |
| Benchmarks | `list_benchmarks`, `get_benchmark`, `latest_benchmarks_by_recipe`, `list_recipe_benchmarks`, `run_benchmark`, `compare_benchmarks`, `delete_benchmark` |
| Models | `list_models`, `get_model`, `get_model_presence`, `verify_model`, `download_model`, `model_download_status`, `cancel_model_download`, `sync_model`, `delete_model`, `list_model_sources`, `set_model_sources` |
| Images | `list_images`, `pull_image`, `image_pull_status`, `cancel_image_pull`, `get_image_presence`, `sync_image`, `delete_image`, `get_image_registry`, `start_image_registry`, `stop_image_registry`, `seed_image_registry` |
| Nodes | `list_nodes`, `get_node`, `discover_nodes`, `get_node_diagnostics`, `add_node`, `update_node`, `remove_node`, `get_node_host_key`, `install_node_agent`, `update_node_agent`, `probe_node_outbound`, `get_fabric`, `apply_fabric`, `run_discovery`, `get_discovery_validation` |
| Node health | `get_node_signals`, `get_node_events`, `get_node_helper`, `get_node_health`, `diagnose_node`, `treat_node`, `get_node_doctor_history` |
| Memory and caches | `get_memory`, `get_usage_history`, `kill_gpu_process`, `list_cache`, `clean_cache`, `clean_all_caches` |

`create_deployment` takes everything a deploy does: `recipe_id`, `name`, `engine`, `variant`, `model`, `params`, `extra_args`, `nodes` (node addresses, head first) and `allow_missing_model`, plus `skip_preflight`. `plan_deployment`, `run_preflight` and `schedule_deployment` take the same knobs. `tools/list` gives each tool's full schema, and `server/discover`'s `instructions` give the model the usual sequence: plan, pre-flight, create, then poll `get_deployment`.

Three tools pass a secret through the conversation: `set_secret`, and `install_node_agent` with `password` or `key` auth. `install_node_agent` with `control_plane_key` needs none. Prefer the UI for the others when that matters.

## Beyond tools

Everything below is optional in the spec, and every one of it is served. `server/discover` (and, for a 2025 client, `initialize`) lists the capabilities.

### Resources

The cluster's state, readable by URI, each one a read-only tool under another name (so a resource returns exactly what the tool does):

| Resource | Is |
|---|---|
| `spark-pulse://runs`, `…/nodes`, `…/memory`, `…/recipes`, `…/models`, `…/images`, `…/engines`, `…/benchmarks`, `…/settings`, `…/scheduled-deploys` | the matching list |
| `spark-pulse://runs/{id}`, `…/runs/{id}/logs`, `…/runs/{id}/events`, `…/runs/{id}/metrics` | one run |
| `spark-pulse://nodes/{node_id}`, `…/recipes/{recipe_id}`, `…/models/{model_id}`, `…/benchmarks/{id}` | one item |

`resources/list` and `resources/templates/list` give them; `resources/read` reads one as `application/json`. A variable is percent-encoded, so a recipe id with a slash is `spark-pulse://recipes/bundled%2Fqwen3.8-27b`. An unknown URI is `-32602` *Resource not found*. Live state carries `ttlMs: 0`; recipes and engines, a minute.

### Prompts

`deploy_recipe` (plan, pre-flight, deploy and watch one recipe), `diagnose_run` (why a run is not serving, with the run embedded), `cluster_health` (every node, its memory and its findings) and `benchmark_run`.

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

## Pointing a client at it

**Claude Code**

```bash
claude mcp add --transport http spark-pulse http://spark-a:8100/mcp
```

With sign-in on, the first use opens your browser to sign in and approve it (`/mcp` in Claude Code shows the state).

**A client that connects to a URL** (Claude Desktop custom connectors, Cursor, VS Code):

```json
{
  "mcpServers": {
    "spark-pulse": {
      "url": "http://spark-a:8100/mcp"
    }
  }
}
```

**A client that starts a process** (with sign-in on, the bridge opens your browser the first time):

```json
{
  "mcpServers": {
    "spark-pulse": {
      "command": "spark-pulse",
      "args": ["mcp"],
      "env": {
        "SPARK_PULSE_URL": "http://spark-a:8100"
      }
    }
  }
}
```

**Settings → Access** in the UI shows the endpoint for the host it is running on, these snippets with that endpoint filled in, and the tools this build exposes, marked read-only or destructive. The page reads that list from the server (`/api/mcp/tools`, the definitions `tools/list` answers), so it cannot go stale. The older `/mcp` address redirects there.
