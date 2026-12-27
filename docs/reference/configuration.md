# Configuration

## Where settings come from

```mermaid
flowchart LR
  A["spark_pulse/config.yaml<br/>bundled defaults"] --> B["~/.config/spark-pulse/settings.json<br/>your overrides"]
  B --> C["environment variables"]
  C --> D["what the process uses"]
```

Later wins. Secrets live apart, in `~/.config/spark-pulse/secrets.json` (mode `0600`), and are never returned unmasked by the API.

In HA mode (PostgreSQL plus a cluster key) settings and secrets are shared state instead: one settings row and one sealed secrets row in the database (`spark_pulse/config_store.py`), imported from the files once on the first HA start. `database_url` is the exception: it is how a replica finds the database, so it stays in that replica's own `settings.json`. Environment variables are still per process and still win. See the [HA runbook](../guide/ha-runbook.md).

## Core

| Key | Default | What it does |
|---|---|---|
| `webui_port` | `8100` | Port the UI and API listen on. |
| `job_retention_days` | `7` | How long finished deployment records are kept. |
| `deploy_ready_timeout_seconds` | `900` | How long a deploy waits for an engine to report ready. |
| `docker_pull_stall_timeout_seconds` | `600` | Seconds of *silence* from a pull — no bytes at all, not merely slow — before it is failed rather than left holding a worker thread. A pull is also retried up to three times before the deployment is failed. `0` disables. |
| `thread_pool_size` | `40` | Worker threads for synchronous request handlers. |
| `default_port_range_start` / `_end` | `9000` / `9100` | Port range a run takes when its recipe names no port, or when a node already holds the one it names. |
| `database_url` | *(empty)* | Empty means SQLite under `~/.config/spark-pulse`. A SQLAlchemy URL otherwise. |
| `cors_allowed_origins` | `[]` | Browser origins allowed to call this API. Empty means this port on `localhost`/`127.0.0.1` (and the Vite dev ports in simulation only). **Never `*`** — see the [browser boundary](../architecture/overview.md). |
| `allowed_hosts` | `[]` | Extra `Host` names accepted while sign-in is off; see [Authentication](../authentication.md). File or `SPARK_PULSE_ALLOWED_HOSTS` only. |
| `auth_allow` | *(unset)* | `{subjects, emails, groups}`: who may sign in. Unset admits anyone the provider authenticates. `auth_group_claim` names the group claim. |
| `external_url` | *(empty)* | The address browsers reach this control plane at. Empty works it out from the request; set it behind a proxy so the OIDC `redirect_uri` does not come from the `Host` header. |
| `agent_auto_update` | `true` | Keeps every connected peer's agent on the shipped binary. Env `SPARK_PULSE_AGENT_AUTO_UPDATE`. |

## Features

| Key | Default | What it does |
|---|---|---|
| `benchmarking_enabled` | `false` | Shows the Benchmarks page, and the Benchmark action on a live run. |
| `playground_enabled` | `false` | Shows the Playground page, and the Try it action on a live run. See [Playground](/guide/playground.md). |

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
  narrow_after_start: false  # true lets a recipe's keep_after_start delete files
model_sources:
  - name: hf
    type: hf_hub          # or local_path
    endpoint: https://huggingface.co
    token_secret: hf_token
```

A source's `token_secret` is `hf_token`, or the name of a key in `secrets.json` that ends in `token`. An environment variable is not read for it. `hf_token` is only sent to `https://huggingface.co`, or to the `HF_ENDPOINT` the server was started with; give a mirror a token of its own.

`download_on` says where a download runs. `control` (the default) downloads on the control node. `auto` picks the control node when it has an agent and room, else a node that lacks the model downloads for itself. `node:<id>` pins one node, and a node of the run that lacks the model still downloads for itself. A value that is none of them reads as `control`. Anything but `control` makes the agents check, every ten minutes, that they can reach the Hub.

`replicate_via` says how a model reaches a node from another. `auto` (the default) pulls through the two agents when both can, and falls back to rsync over SSH, saying so. `rsync` is always SSH. `pull` is always the agents and reports its failure. A value that is none of them reads as `auto`. See [Models and replication](../guide/models.md) and [Model transfer](../architecture/model-transfer.md).

`narrow_after_start` says whether a recipe's `keep_after_start` may delete files. Off (the default), nothing is deleted on any machine whatever a recipe says, and no run is warned about it. On, a recipe that lists the files of its model a run still reads has the rest deleted from the run's nodes and the control node once a run of it is ready. Only `true` reads as on. See [Deploying](../guide/deploying.md#files-a-run-stops-reading-after-its-first-start).

`model_sources` is edited on the Models page's Sources section, not through `PUT /api/settings`. Every distinct `hf_hub` endpoint is one the agents check when a setting reads reachability.

## Engines

| Key | Default | What it does |
|---|---|---|
| `default_engine` | `vllm` | Engine used when a recipe does not name one. |
| `engine_indexes` | `[…/spark-pulse-engine/index:latest]` | OCI artifacts listing published engine images. |
| `engine_index_cache_ttl_seconds` | `3600` | How long an index is cached. |
| `engines.<name>.enabled` | `true` | Whether an engine is offered at all. Availability of its image is a separate gate. |

`default_engine`, `engine_indexes` and `engine_index_cache_ttl_seconds` are also read from `SPARK_PULSE_DEFAULT_ENGINE`, `SPARK_PULSE_ENGINE_INDEXES` (comma-separated; set, it makes the indexes read-only in the UI) and `SPARK_PULSE_ENGINE_INDEX_CACHE_TTL_SECONDS`.

## Containers

The `docker:` block is the profile every deployment container is created with:

```yaml
docker:
  privileged: true
  memory_limit_gb: 110
  memory_swap_limit_gb: null
  shm_size_gb: 64
  pids_limit: 4096
  nofile_limit: 1048576
  cache_dirs: [~/.cache/vllm, ~/.cache/flashinfer, ~/.triton]
  keep_entrypoint: false
```

`keep_entrypoint` is read from the file only: the Settings page does not offer it. Off, the launch script runs as PID 1, which is what puts the engine's output in the run log; on, the image's own entrypoint runs and the run log loses it. A file that still holds the retired `cluster_enabled` key loads as it did and the key is ignored.

The block also takes `ipc_host`, `network_host`, `devices`, `cap_add` and `ulimits`, which override the engine's own container profile when set. Anything else is refused.

## Memory

```yaml
memory:
  compact_before_launch: false
  check_before_launch: true
  launch_wait_seconds: 90       # 0 to 3600
  lazy_nccl_communicators: false
  stall_event_ms: 500           # 100 to 60000
  node_tuning: []
```

| Key | What it does |
|---|---|
| `compact_before_launch` | Drops the page cache and compacts memory on each node of a run just before its first rank starts, skipping a node another run is on. Never fails the deploy. |
| `check_before_launch` | After the pull, asks each node again whether the memory the run claims is free; short, it drops the page cache and waits up to `launch_wait_seconds` before failing with the numbers and the holders. |
| `lazy_nccl_communicators` | Experimental. Ranks of a multi-node run get `TORCH_DIST_USE_NCCL2=0`. |
| `stall_event_ms` | A single reclaim or compaction stall at least this long is a node event of its own; shorter ones are only counted. Needs the helper's eBPF probe. |
| `node_tuning` | Which node clean-ups the doctor checks: `desktop`, `bluetooth`, `printing`, `snapd`, `dgx_dashboard`, `fwupd_refresh`, `watermark_boost`, `swappiness`, `splash`. Checking is all it does; a node changes only when an operator applies one from its doctor. |

See [Monitoring](../guide/monitoring.md) and [the doctor](../guide/doctor.md).

## Doctor

```yaml
doctor:
  sweep_interval_seconds: 600   # 0 is off; else 60 to 86400
```

How often the health sweep asks every node for the doctor's light checks: one read per node through its agent, never SSH, never a repair.

## Mods

```yaml
mod:
  network_policy: warn   # allow, warn or deny
```

What a mod that reaches the network is met with when a deploy resolves it: `warn` logs it, `deny` refuses the deploy, `allow` says nothing.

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
  container_name: spark-pulse-registry
  image: registry:3
```

`host` is the only editable key (Settings, Containers). `off` keeps no registry: every node pulls from upstream, and the pre-flight blocks a node that reports upstream unreachable. A node id runs the registry on that node through its agent (host networking, bound to the node's address) and seeds it there with a containerised `skopeo`; every node, that one included, pulls through its agent's loopback relay.

## OCI recipe collections

| Key | Default | Environment |
|---|---|---|
| `oci_auto_update_enabled` | `false` | `OCI_AUTO_UPDATE_ENABLED` |
| `oci_auto_update_overwrite_local` | `false` | `OCI_AUTO_UPDATE_OVERWRITE_LOCAL` |
| `oci_cache_ttl_seconds` | `300` | `OCI_CACHE_TTL_SECONDS` |
| `oci_background_check_interval_seconds` | `900` | `OCI_BACKGROUND_CHECK_INTERVAL_SECONDS` |

The auto-update switch and `oci_auto_update_overwrite_local` are edited through `PUT /api/oci/auto-update/settings` (Recipes → Sources), not `PUT /api/settings`, and are saved like any other setting. While `OCI_AUTO_UPDATE_ENABLED` or `OCI_AUTO_UPDATE_OVERWRITE_LOCAL` is set in the environment it decides, and saving that value is refused. While auto-update is on, the background check (every `oci_background_check_interval_seconds`, on the leader) installs the updates it finds; while it is off it only logs them. There is no cron schedule.

## Kubernetes

```yaml
kubernetes:
  namespace: spark-pulse
  hf_cache: pvc                      # or hostPath
  hf_cache_claim: spark-pulse-hf-cache
  hf_cache_path: /var/lib/spark-pulse/huggingface
  hf_token_secret: spark-pulse-hf-token
```

Read only by the Kubernetes backend, which renders manifests and runs nothing (`POST /api/deployments/plan/kubernetes`). Not editable from Settings.

## MCP and authentication

| Key | Default | What it does |
|---|---|---|
| `mcp_enabled` | `true` | Mounts the MCP JSON-RPC endpoint. |
| `mcp_path` | `/mcp` | Where it is mounted. |
| `auth_enabled` | `false` | Turns on OIDC login and session cookies. |
| `oidc_provider_url`, `oidc_client_id` | *(empty)* | Your provider. |
| `oidc_client_secret` | *(empty)* | Stored in `secrets.json`, never returned by the API. |
| `hf_token` | *(secret)* | Hugging Face token. Only ever returned masked. A run hands it to rank zero only; a download on a node hands it to that node only. `HF_TOKEN` in the environment wins. |

## Environment variables

| Variable | Overrides |
|---|---|
| `WEBUI_PORT` | `webui_port` |
| `SPARK_PULSE_DATABASE_URL` | `database_url` |
| `SPARK_PULSE_AUTH_ENABLED` | `auth_enabled` |
| `SPARK_PULSE_MCP_ENABLED` | `mcp_enabled` |
| `SPARK_PULSE_BENCHMARKING_ENABLED` | `benchmarking_enabled` |
| `SPARK_PULSE_PLAYGROUND_ENABLED` | `playground_enabled` |
| `SPARK_PULSE_CONTROL_AGENT` | `control_plane.agent`, see [Control plane](#control-plane). A value that is neither `auto` nor `off` stops startup, naming it. |
| `SPARK_PULSE_CLUSTER_KEY_FILE` | Absolute path of the [cluster key](../guide/ha-runbook.md#the-cluster-key). With a PostgreSQL `database_url` it turns on HA mode, and a path that cannot be read then stops startup. `spark-pulse cluster key rotate` [points it at a new key](../guide/ha-runbook.md#rotating-the-key). |
| `SPARK_PULSE_ADVERTISE_URL` | `control_plane.advertise_url`, see [Control plane](#control-plane). `spark-pulse start --workers` above 1 is refused in every mode: replicas are separate processes, never workers. |
| `SPARK_PULSE_AGENT_AUTO_UPDATE` | `agent_auto_update`. |
| `SPARK_PULSE_DEFAULT_ENGINE`, `SPARK_PULSE_ENGINE_INDEXES`, `SPARK_PULSE_ENGINE_INDEX_CACHE_TTL_SECONDS` | The engine keys, see [Engines](#engines). |
| `OCI_AUTO_UPDATE_ENABLED`, `OCI_AUTO_UPDATE_OVERWRITE_LOCAL`, `OCI_CACHE_TTL_SECONDS`, `OCI_BACKGROUND_CHECK_INTERVAL_SECONDS` | The OCI keys of the same name. |
| `HF_TOKEN` | `hf_token`. |
| `SPARK_PULSE_BIND_HOST` | The address uvicorn was told to bind, set by the CLI and the systemd unit from `--host`. A non-loopback bind with auth off stops startup. |
| `SPARK_PULSE_ALLOW_INSECURE_BIND` | `1` accepts a non-loopback bind with auth off. |
| `HF_HUB_DISABLE_SHARED_BLOBS` | Set to `1` unless you set it, so each repository in the Hub cache stays self-contained. A value of yours wins; startup warns once if it ends up off. |
| `SIMULATION_MODE` | Runs everything against the simulated cluster. |
| `SPARK_PULSE_SIM_PROFILE`, `SPARK_PULSE_SIM_FLEET` | Simulation only: the hardware every node reports (`workstation`, `mac-mini-m6`, …) and the fleet it seeds (`control-only`; `mixed-mac`: a Spark and a Mac; `duplicate-id`: two Sparks sharing one machine-id). |
| `SPARK_PULSE_SIM_AGENTS` | Simulation only: `0` leaves the simulated nodes without connected agents (on by default). |

## What the API will and will not change

`PUT /api/settings` writes into `settings.json`, and that file is where `auth_enabled` and `oidc_client_secret` are read from — so the editable set is an **allowlist**, not a filter. Without one, `{"auth_enabled": false}` would be the way past every other check.

A nested block (`docker`, `memory`, `mod`, `doctor`, `models`, `image_registry`) is **merged onto the stored block**: only the keys in the request are written, inside one locked write, so keys the page does not know (`devices`, `cap_add`, `ulimits`) and keys another saver wrote stay. A list is replaced whole, and `null` is a value (`memory_limit_gb: null` is "no limit"), never a removal. To go back to the default, name the key in `unset`, a list of `block.key` paths (`{"unset": ["docker.memory_limit_gb"]}`): the stored key is removed, so the packaged default, or the engine's own profile for a docker limit, applies again. Every write of `settings.json` and `secrets.json` is one read-modify-write under a process lock and an `flock` on a sibling `.lock` file, so two requests, or the CLI beside the page, never lose each other's keys. The page sends only the rows that changed, and a reset is an `unset`; MCP's `update_settings` takes the same body.

**A block you wrote by hand now reads over the packaged one.** The packaged block sits under the stored one, key by key, which is what makes a reset work (removing a key brings the packaged value back). It also changes an install whose `settings.json` holds a partial `docker:` block: a block without `memory_limit_gb` used to mean no limit and now means the packaged 110, and `privileged` and `shm_size_gb` now apply even where an engine's own profile would have decided. To go back to no limit, write `"memory_limit_gb": null`; an explicit `null` is kept through the load and reaches the container's plan as no limit. A request is also refused (400, naming the field) when its merged result contradicts itself: a port range that ends before it starts, or a swap limit under the memory limit it includes, or a key both set and unset. Only a pair the request touches is judged, so an install already holding an odd value can still save something else.

Three kinds, kept apart:

- **Editable** — the allowlist: `webui_port`, the port range, `agent_auto_update`, `job_retention_days`, `deploy_ready_timeout_seconds`, `docker_pull_stall_timeout_seconds`, `benchmarking_enabled`, `playground_enabled`, the engine keys and `engines`, plus the nested `docker:`, `mod:`, `models:`, `memory:`, `doctor:` and `image_registry:` blocks, each with its own key allowlist (`image_registry` takes `host` only). An unknown key is a 400, not ignored.
- **Reported, not editable** — the `cluster` block (`available`, `node_count`), `defaults` (every editable setting as the install ships it, which is what a row's reset returns to), `env_fixed` (each editable field this process's environment is deciding, and the variable), and the `environment` block: database (its `database_url` with any password stripped), `external_url`, CORS origins, auth, `control_agent`, `advertise_url`, the leader lease, where settings are stored (`config_store`: `files` or `database`), which fields this process's environment pins (`env_overrides`), MCP and the image registry. So you can see how the process is configured without a browser being able to change it.
- **Secret** — `hf_token`, only ever masked.
