# Configuration

## Where settings come from

```mermaid
flowchart LR
  A["spark_pulse/config.yaml<br/>bundled defaults"] --> B["~/.config/spark-pulse/settings.json<br/>your overrides"]
  B --> C["environment variables"]
  C --> D["what the process uses"]
```

Later wins. Secrets live apart, in `~/.config/spark-pulse/secrets.json` (mode `0600`), and are never returned unmasked by the API.

## Core

| Key | Default | What it does |
|---|---|---|
| `webui_port` | `8100` | Port the UI and API listen on. |
| `runtime` | `native` | Deployment runtime. `native` — Spark Pulse drives Docker through the engine registry — is the only one. |
| `job_retention_days` | `7` | How long finished deployment records are kept. |
| `deploy_ready_timeout_seconds` | `900` | How long a deploy waits for an engine to report ready. |
| `docker_pull_stall_timeout_seconds` | `600` | Seconds of *silence* from a pull — no bytes at all, not merely slow — before it is failed rather than left holding a worker thread. A pull is also retried up to three times before the deployment is failed. `0` disables. |
| `thread_pool_size` | `40` | Worker threads for synchronous request handlers. |
| `default_port_range_start` / `_end` | `9000` / `9100` | Port range a run takes when its recipe names no port, or when a node already holds the one it names. |
| `database_url` | *(empty)* | Empty means SQLite under `~/.config/spark-pulse`. A SQLAlchemy URL otherwise. |
| `cors_allowed_origins` | `[]` | Browser origins allowed to call this API. Empty means the sensible defaults. **Never `*`** — see the [browser boundary](../architecture/overview.md). |

## Cluster and features

| Key | Default | What it does |
|---|---|---|
| `cluster_enabled` | `false` | Forces recipes marked `cluster_only` on the Recipes page. They are offered anyway once a second node is enrolled, so this is an override for a cluster still being built. |
| `benchmarking_enabled` | `false` | Shows the Benchmarks tab of Runs, and the Benchmark action on a live run. |

## Control plane

| Key | Default | What it does |
|---|---|---|
| `control_plane.agent` | `auto` | `auto` runs an agent for this machine and registers it as the control node. `off` is control-only: no local agent, no control node row, no image registry on this machine. Env `SPARK_PULSE_CONTROL_AGENT`; `spark-pulse start --control-only`; `spark-pulse install --role control`. A spelling that is neither stops startup naming it. Must be `off` on every HA replica. |
| `control_plane.advertise_url` | *(empty)* | The `https://` address other replicas and agents reach this process at; it goes into the leader lease and is what a standby proxies to. Required in HA mode. Env `SPARK_PULSE_ADVERTISE_URL`; `spark-pulse install --advertise-url`. |
| `SPARK_PULSE_CLUSTER_KEY_FILE` | *(unset)* | Absolute path of the [cluster key](../guide/ha-runbook.md#the-cluster-key). With a PostgreSQL `database_url` it turns on HA mode. |

Both `control_plane` keys, and the lease holder and term, are reported by `GET /api/settings` under `environment`, not editable there. A node's `schedulable` flag is per node: see [Nodes](../guide/nodes.md#schedulable).

## Models

```yaml
models:
  download_on: control   # control, auto, or node:<id>
  replicate_via: auto    # auto, rsync, or pull
```

`download_on` says where a download runs. `control` (the default) downloads on the control node. `auto` picks the control node when it has an agent and room, else a node that lacks the model downloads for itself. `node:<id>` pins one node, and a node of the run that lacks the model still downloads for itself. A value that is none of them reads as `control`. Anything but `control` makes the agents check, every ten minutes, that they can reach the Hub.

`replicate_via` says how a model reaches a node from another. `auto` (the default) pulls through the two agents when both can, and falls back to rsync over SSH, saying so. `rsync` is always SSH. `pull` is always the agents and reports its failure. See [Models and replication](../guide/models.md).

## Engines

| Key | Default | What it does |
|---|---|---|
| `default_engine` | `vllm` | Engine used when a recipe does not name one. |
| `engine_indexes` | `[…/spark-pulse-engine/index:latest]` | OCI artifacts listing published engine images. |
| `engine_index_cache_ttl_seconds` | `3600` | How long an index is cached. |
| `engines.<name>.enabled` | `true` | Whether an engine is offered at all. Availability of its image is a separate gate. |

## Containers

The `docker:` block is the profile every deployment container is created with:

```yaml
docker:
  privileged: true
  memory_limit_gb: 110
  shm_size_gb: 64
  pids_limit: 4096
  nofile_limit: 1048576
  cache_dirs: [~/.cache/vllm, ~/.cache/flashinfer, ~/.triton]
  keep_entrypoint: false
```

## Image registry

```yaml
image_registry:
  host: ""             # control, off, or a node id; empty is control (off without a control agent, or under HA)
  mode: local          # or "proxy" for a pull-through cache
  port: 5000
  address: ""          # empty means detect; never bound to every interface
  upstream: https://ghcr.io
  ttl: "0"             # blob TTL in proxy mode; "0" never expires
  data_dir: ""         # empty means ~/.local/share/spark-pulse/registry (a named volume on a node)
```

`host` is the only editable key (Settings, Containers). `off` keeps no registry: every node pulls from upstream, and the pre-flight blocks a node that reports upstream unreachable. A node id runs the registry on that node through its agent (host networking, bound to the node's address) and seeds it there with a containerised `skopeo`; every node, that one included, pulls through its agent's loopback relay.

## OCI recipe collections

| Key | Default |
|---|---|
| `oci_auto_update_enabled` | `false` |
| `oci_auto_update_schedule` | `0 2 * * *` |
| `oci_auto_update_overwrite_local` | `false` |
| `oci_cache_ttl_seconds` | `300` |
| `oci_background_check_interval_seconds` | `900` |

## MCP and authentication

| Key | Default | What it does |
|---|---|---|
| `mcp_enabled` | `true` | Mounts the MCP JSON-RPC endpoint. |
| `mcp_path` | `/mcp` | Where it is mounted. |
| `auth_enabled` | `false` | Turns on OIDC login and session cookies. |
| `oidc_provider_url`, `oidc_client_id` | *(empty)* | Your provider. |
| `oidc_client_secret` | *(empty)* | Stored in `secrets.json`, never returned by the API. |
| `hf_token` | *(secret)* | Hugging Face token. Only ever returned masked, and never sent to a worker node. |

## Environment variables

| Variable | Overrides |
|---|---|
| `WEBUI_PORT` | `webui_port` |
| `SPARK_PULSE_DATABASE_URL` | `database_url` |
| `SPARK_PULSE_AUTH_ENABLED` | `auth_enabled` |
| `SPARK_PULSE_MCP_ENABLED` | `mcp_enabled` |
| `SPARK_PULSE_BENCHMARKING_ENABLED` | `benchmarking_enabled` |
| `SPARK_PULSE_CONTROL_AGENT` | `control_plane.agent`, see [Control plane](#control-plane). A value that is neither `auto` nor `off` stops startup, naming it. |
| `SPARK_PULSE_CLUSTER_KEY_FILE` | Absolute path of the [cluster key](../guide/ha-runbook.md#the-cluster-key). With a PostgreSQL `database_url` it turns on HA mode, and a path that cannot be read then stops startup. `spark-pulse cluster key rotate` [points it at a new key](../guide/ha-runbook.md#rotating-the-key). |
| `SPARK_PULSE_ADVERTISE_URL` | `control_plane.advertise_url`, see [Control plane](#control-plane). `spark-pulse start --workers` above 1 is refused in every mode: replicas are separate processes, never workers. |
| `SIMULATION_MODE` | Runs everything against the simulated cluster. |

## What the API will and will not change

`PUT /api/settings` writes into `settings.json`, and that file is where `auth_enabled` and `oidc_client_secret` are read from — so the editable set is an **allowlist**, not a filter. Without one, `{"auth_enabled": false}` would be the way past every other check.

Three kinds, kept apart:

- **Editable** — the allowlist above, plus the `docker:` and `mod:` blocks, which have their own key allowlists.
- **Reported, not editable** — the `environment` block: database, CORS origins, auth, MCP, image registry. So you can see how the process is configured without a browser being able to change it. A `database_url` comes back with any password stripped.
- **Secret** — `hf_token`, only ever masked.
