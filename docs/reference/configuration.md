---
title: Configuration
description: Every setting Spark Pulse reads, its default, the environment variable that overrides it and whether Settings can change it.
---

## Where settings come from

```mermaid
flowchart LR
  A["spark_pulse/config.yaml<br/>bundled defaults"] --> B["~/.config/spark-pulse/settings.json<br/>your overrides"]
  B --> C["environment variables"]
  C --> D["what the process uses"]
```

Later wins. Secrets live apart, in `~/.config/spark-pulse/secrets.json` (mode `0600`), and are never returned unmasked by the API.

In HA mode (PostgreSQL plus a cluster key) settings and secrets are shared state instead: one settings row and one sealed secrets row in the database (`spark_pulse/config_store.py`), imported from the files once on the first HA start. `database_url` is the exception: it is how a replica finds the database, so it stays in that replica's own `settings.json`. Environment variables are still per process and still win. See the [HA runbook](../guide/ha-runbook.md).


## Every setting

Generated from `spark_pulse/config.yaml`, the Settings allowlist and `spark_pulse/config_help.py` by `scripts/generate-reference.py`. A key written `a.b` is key `b` of block `a` in `settings.json`.

### Settings can change

These keys are on the allowlist of `PUT /api/settings`, so the Settings page, the API and MCP's `update_settings` can write them. A variable in the *Environment* column, when set, decides and the key cannot be saved.

<!-- generated:config-settings -->
| Key | Default | Environment | What it does |
|---|---|---|---|
| `agent_auto_update` | `true` | `SPARK_PULSE_AGENT_AUTO_UPDATE` | Keeps every connected node's agent on the shipped binary. |
| `benchmarking_enabled` | `false` | `SPARK_PULSE_BENCHMARKING_ENABLED` | Shows the Benchmarks page and the Benchmark action on a live run. |
| `default_engine` | `vllm` | `SPARK_PULSE_DEFAULT_ENGINE` | The engine a recipe that names none runs on. |
| `default_port_range_end` | `9100` |  | Last port of that range. |
| `default_port_range_start` | `9000` |  | First port a run takes when its recipe names none, or the node holds the one it names. |
| `deploy_ready_timeout_seconds` | `900` |  | How long a run waits for its engine to report ready. |
| `docker_pull_stall_timeout_seconds` | `600` |  | Seconds of silence from an image pull, no bytes at all, before it is failed. A pull is retried up to three times. 0 turns the check off. |
| `engine_index_cache_ttl_seconds` | `3600` | `SPARK_PULSE_ENGINE_INDEX_CACHE_TTL_SECONDS` | How long a fetched engine index is cached. |
| `engine_indexes` | `["ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/index:latest"]` | `SPARK_PULSE_ENGINE_INDEXES` | OCI artifacts that list the published engine images. Set in the environment, the list is read-only in the UI. |
| `job_retention_days` | `7` |  | How long finished run records are kept. |
| `playground_enabled` | `false` | `SPARK_PULSE_PLAYGROUND_ENABLED` | Shows the Playground page and the Try it action on a live run. |
| `webui_port` | `8100` | `WEBUI_PORT` | Port the UI and API listen on. |
| `docker.cache_dirs` | `["~/.cache/vllm", "~/.cache/flashinfer", "~/.triton"]` |  | Directories under the operator's home that the engine caches live in, bound into every container. |
| `docker.cap_add` | the engine's own profile |  | Linux capabilities added to the container, in place of the engine's own profile. |
| `docker.devices` | the engine's own profile |  | Devices passed into the container, in place of the engine's own profile. |
| `docker.ipc_host` | the engine's own profile |  | Share the host's IPC namespace, in place of the engine's own profile. |
| `docker.keep_entrypoint` | `false` |  | Keep the image's own entrypoint instead of running the launch script as PID 1. Off, the engine's output is in the run log; on, it is not. Not offered on the Settings page. |
| `docker.memory_limit_gb` | `110.0` |  | Memory limit of an engine container in GB. `null` is no limit. |
| `docker.memory_swap_limit_gb` | `null` |  | Memory plus swap limit in GB. `null` is no limit. |
| `docker.network_host` | the engine's own profile |  | Use the host's network, in place of the engine's own profile. |
| `docker.nofile_limit` | `1048576` |  | Open file limit of an engine container. |
| `docker.pids_limit` | `4096` |  | Process limit of an engine container. |
| `docker.privileged` | `true` |  | Run engine containers privileged. |
| `docker.shm_size_gb` | `64` |  | Shared memory size in GB. |
| `docker.ulimits` | the engine's own profile |  | Ulimits of the container, in place of the engine's own profile. |
| `doctor.sweep_interval_seconds` | `600` |  | How often the health sweep reads every node's light checks. 0 is off, otherwise 60 to 86400. |
| `engines.<name>.enabled` | `true` |  | Whether an engine is offered. Whether its image exists is a separate check. |
| `image_registry.host` | empty, which is `control` |  | Where the registry runs: `control`, `off`, or a node id. `off` keeps none and every node pulls from upstream. |
| `memory.check_before_launch` | `true` |  | After the pull, ask each node again whether the memory the run claims is free; if not, drop the page cache and wait before failing with the numbers and the holders. |
| `memory.compact_before_launch` | `false` |  | Drop the page cache and compact memory on each node of a run just before its first rank starts. Skips a node another run is on. Never fails the run. |
| `memory.launch_wait_seconds` | `90` |  | How long that check waits, 0 to 3600. |
| `memory.lazy_nccl_communicators` | `false` |  | Experimental. Ranks of a multi-node run get `TORCH_DIST_USE_NCCL2=0`, so NCCL communicators are made lazily. |
| `memory.node_tuning` | empty |  | Which node clean-ups the doctor checks. Checking changes nothing; a node changes only when an operator applies one. |
| `memory.stall_event_ms` | `500` |  | A reclaim or compaction stall at least this long, 100 to 60000 ms, is a node event of its own. Needs the helper's eBPF probe. |
| `mod.network_policy` | `warn` |  | What a mod that reaches the network meets when a run resolves it: `allow`, `warn` or `deny`. |
| `models.download_on` | `control` |  | Where a download runs: `control`, `auto`, or `node:<id>`. |
| `models.narrow_after_start` | `false` |  | Lets a recipe's `keep_after_start` delete the files a run no longer reads once it is ready. |
| `models.replicate_via` | `auto` |  | How a model reaches a node from another: `auto`, `rsync` or `pull`. |
<!-- /generated:config-settings -->

### Read from the file or the environment

These are not on the allowlist. Change them in `~/.config/spark-pulse/settings.json` (or `secrets.json` for secrets), in the environment, or where the row says. `auth_enabled` and the sign-in secret are here on purpose: the API must not be a way to switch sign-in off.

<!-- generated:config-other -->
| Key | Default | Environment | What it does |
|---|---|---|---|
| `allowed_hosts` | empty |  | Extra `Host` names accepted while sign-in is off. Also read from `SPARK_PULSE_ALLOWED_HOSTS`, comma separated. |
| `auth_allow` | unset |  | Who may sign in: `subjects`, `emails`, `groups`. Unset admits anyone the provider authenticates. |
| `auth_enabled` | `false` | `SPARK_PULSE_AUTH_ENABLED` | Turns on sign-in with OpenID Connect. Read from the settings file and the environment only, never from the API. |
| `auth_group_claim` | `groups` |  | The claim of the identity token that carries group names. |
| `cors_allowed_origins` | empty |  | Browser origins allowed to call the API. Empty means this port on localhost. Never `*`. |
| `database_url` | empty | `SPARK_PULSE_DATABASE_URL` | A SQLAlchemy URL. Empty means SQLite under `~/.config/spark-pulse`. |
| `external_url` | empty |  | The address browsers reach this control plane at; set it behind a proxy so the sign-in redirect does not come from the `Host` header. |
| `mcp_enabled` | `true` | `SPARK_PULSE_MCP_ENABLED` | Mounts the MCP endpoint. |
| `mcp_path` | `/mcp` |  | Where the MCP endpoint is mounted. |
| `model_sources` | the Hugging Face Hub |  | Where models come from: a list of `{name, type, endpoint, token_secret}`. Edited on the Models page. |
| `oci_auto_update_enabled` | `false` | `OCI_AUTO_UPDATE_ENABLED` | Installs the collection updates the background check finds. Off, it only logs them. |
| `oci_auto_update_overwrite_local` | `false` | `OCI_AUTO_UPDATE_OVERWRITE_LOCAL` | Lets an update replace an installed recipe you changed locally. Off, it skips that recipe. |
| `oci_background_check_interval_seconds` | `900` | `OCI_BACKGROUND_CHECK_INTERVAL_SECONDS` | How often the leader checks for collection updates. |
| `oci_cache_ttl_seconds` | `300` | `OCI_CACHE_TTL_SECONDS` | How long a registry listing is cached. |
| `oidc_client_id` | empty |  | The client id registered with it. |
| `oidc_client_secret` | empty |  | The client secret. Kept in `secrets.json`, never returned by the API. |
| `oidc_provider_url` | empty |  | Your OpenID Connect provider. |
| `thread_pool_size` | `40` |  | Worker threads for synchronous request handlers. |
| `control_plane.advertise_url` | empty | `SPARK_PULSE_ADVERTISE_URL` | The `https://` address other replicas and agents reach this process at. Required in HA. |
| `control_plane.agent` | `auto` | `SPARK_PULSE_CONTROL_AGENT` | `auto` runs an agent for this machine and registers it as the control node; `off` is control-only. A spelling that is neither stops startup. Must be `off` on every replica in HA. |
| `image_registry.address` | empty |  | Address nodes reach it at. Empty detects it; it is never bound to every interface. |
| `image_registry.container_name` | `spark-pulse-registry` |  | Name of the registry container. |
| `image_registry.data_dir` | empty |  | Where the registry keeps its data. Empty means `~/.local/share/spark-pulse/registry`. |
| `image_registry.image` | `registry:3` |  | Image the registry runs. |
| `image_registry.mode` | `local` |  | `local` is a registry seeded on purpose; `proxy` is a pull-through cache. |
| `image_registry.port` | `5000` |  | Port of the registry. |
| `image_registry.ttl` | `0` |  | How long a blob lives in `proxy` mode. `0` never expires. |
| `image_registry.upstream` | `https://ghcr.io` |  | The registry a proxy caches, and where a node pulls from when the registry is off. |
| `kubernetes.hf_cache` | `pvc` |  | How the rendered run mounts the model cache: `pvc` or `hostPath`. |
| `kubernetes.hf_cache_claim` | `spark-pulse-hf-cache` |  | Name of the PersistentVolumeClaim, with `pvc`. |
| `kubernetes.hf_cache_path` | `/var/lib/spark-pulse/huggingface` |  | Path on the node, with `hostPath`. |
| `kubernetes.hf_token_secret` | `spark-pulse-hf-token` |  | Name of the Secret that holds the Hugging Face token. |
| `kubernetes.namespace` | `spark-pulse` |  | Namespace the rendered manifests name. |
<!-- /generated:config-other -->

Secrets live in `secrets.json`: `hf_token` (the Hugging Face token, only returned masked; `HF_TOKEN` in the environment wins; a run hands it to rank zero only and a download on a node hands it to that node only) and `oidc_client_secret`.

## Control plane

`control_plane.agent` is `auto` or `off`: `off` is control-only, with no local agent, no control node row and no image registry on this machine. It is also set by `spark-pulse start --control-only` and `spark-pulse install --role control`. `control_plane.advertise_url` is what a standby proxies to and what goes into the leader lease. `SPARK_PULSE_CLUSTER_KEY_FILE` is the absolute path of the [cluster key](../guide/ha-runbook.md#the-cluster-key); with a PostgreSQL `database_url` it turns on HA mode.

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

`default_engine`, `engine_indexes` and `engine_index_cache_ttl_seconds` are also read from `SPARK_PULSE_DEFAULT_ENGINE`, `SPARK_PULSE_ENGINE_INDEXES` (comma-separated; set, it makes the indexes read-only in the UI) and `SPARK_PULSE_ENGINE_INDEX_CACHE_TTL_SECONDS`. `engines.<name>.enabled` has a row for each engine in `config.yaml` (`vllm`, `sglang`, `llama-cpp`, `trtllm`, `modular-max`, `atlas`); an engine not listed is enabled.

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

`node_tuning` takes ids from the doctor's catalogue: `desktop`, `bluetooth`, `printing`, `snapd`, `dgx_dashboard`, `fwupd_refresh`, `watermark_boost`, `swappiness`, `splash`.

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

## MCP and sign-in

`mcp_enabled` and `mcp_path` mount the [MCP endpoint](mcp.md). `auth_enabled`, `oidc_provider_url`, `oidc_client_id` and the client secret turn on sign-in; setting `auth_enabled` without the other three stops startup. See [Authentication](../authentication.md).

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
| `HF_ENDPOINT` | The Hub address the server was started with. `hf_token` is sent to it as well as to `https://huggingface.co`. |
| `SPARK_PULSE_ALLOWED_HOSTS` | `allowed_hosts`, comma separated. |
| `SPARK_PULSE_URL` | The control plane the CLI talks to (`spark-pulse mcp`, `node join-token`). Default: this machine. |
| `SPARK_PULSE_JOIN_TOKEN` | The join token `spark-pulse install --role agent` reads, when not given by file or stdin. |
| `SPARK_PULSE_COPY_TO` | The target URL of `spark-pulse db copy`, so a password stays off the command line. |
| `SPARK_PULSE_ROLE`, `SPARK_PULSE_REPLICA` | Written into the service's env file by `spark-pulse install --role control` and `--replica`. Not set by hand. |
| `SPARK_PULSE_BIND_HOST` | The address uvicorn was told to bind, set by the CLI and the systemd unit from `--host`. A non-loopback bind with auth off stops startup. |
| `SPARK_PULSE_ALLOW_INSECURE_BIND` | `1` accepts a non-loopback bind with auth off. |
| `HF_HUB_DISABLE_SHARED_BLOBS` | Set to `1` unless you set it, so each repository in the Hub cache stays self-contained. A value of yours wins; startup warns once if it ends up off. |
| `SIMULATION_MODE` | Runs everything against the simulated cluster. |
| `SPARK_PULSE_SIM_PROFILE`, `SPARK_PULSE_SIM_FLEET` | Simulation only: the hardware every node reports (`workstation`, `mac-mini-m6`, …) and the fleet it seeds (`control-only`, or `mixed-mac`: a Spark and a Mac). |

## What the API will and will not change

`PUT /api/settings` writes into `settings.json`, and that file is where `auth_enabled` and `oidc_client_secret` are read from — so the editable set is an **allowlist**, not a filter. Without one, `{"auth_enabled": false}` would be the way past every other check.

A nested block (`docker`, `memory`, `mod`, `doctor`, `models`, `image_registry`) is **merged onto the stored block**: only the keys in the request are written, inside one locked write, so keys the page does not know (`devices`, `cap_add`, `ulimits`) and keys another saver wrote stay. A list is replaced whole, and `null` is a value (`memory_limit_gb: null` is "no limit"), never a removal. To go back to the default, name the key in `unset`, a list of `block.key` paths (`{"unset": ["docker.memory_limit_gb"]}`): the stored key is removed, so the packaged default, or the engine's own profile for a docker limit, applies again. Every write of `settings.json` and `secrets.json` is one read-modify-write under a process lock and an `flock` on a sibling `.lock` file, so two requests, or the CLI beside the page, never lose each other's keys. The page sends only the rows that changed, and a reset is an `unset`; MCP's `update_settings` takes the same body.

**A block you wrote by hand now reads over the packaged one.** The packaged block sits under the stored one, key by key, which is what makes a reset work (removing a key brings the packaged value back). It also changes an install whose `settings.json` holds a partial `docker:` block: a block without `memory_limit_gb` used to mean no limit and now means the packaged 110, and `privileged` and `shm_size_gb` now apply even where an engine's own profile would have decided. To go back to no limit, write `"memory_limit_gb": null`; an explicit `null` is kept through the load and reaches the container's plan as no limit. A request is also refused (400, naming the field) when its merged result contradicts itself: a port range that ends before it starts, or a swap limit under the memory limit it includes, or a key both set and unset. Only a pair the request touches is judged, so an install already holding an odd value can still save something else.

Three kinds, kept apart:

- **Editable** — the allowlist: `webui_port`, the port range, `agent_auto_update`, `job_retention_days`, `deploy_ready_timeout_seconds`, `docker_pull_stall_timeout_seconds`, `benchmarking_enabled`, `playground_enabled`, the engine keys and `engines`, plus the nested `docker:`, `mod:`, `models:`, `memory:`, `doctor:` and `image_registry:` blocks, each with its own key allowlist (`image_registry` takes `host` only). An unknown key is a 400, not ignored.
- **Reported, not editable** — the `cluster` block (`available`, `node_count`), `defaults` (every editable setting as the install ships it, which is what a row's reset returns to), `env_fixed` (each editable field this process's environment is deciding, and the variable), and the `environment` block: database (its `database_url` with any password stripped), `external_url`, CORS origins, auth, `control_agent`, `advertise_url`, the leader lease, where settings are stored (`config_store`: `files` or `database`), which fields this process's environment pins (`env_overrides`), MCP and the image registry. So you can see how the process is configured without a browser being able to change it.
- **Secret** — `hf_token`, only ever masked.

<!-- generated:config-settings -->
| Key | Default | Environment | What it does |
|---|---|---|---|
| `agent_auto_update` | `true` | `SPARK_PULSE_AGENT_AUTO_UPDATE` | Keeps every connected node's agent on the shipped binary. |
| `benchmarking_enabled` | `false` | `SPARK_PULSE_BENCHMARKING_ENABLED` | Shows the Benchmarks page and the Benchmark action on a live run. |
| `default_engine` | `vllm` | `SPARK_PULSE_DEFAULT_ENGINE` | The engine a recipe that names none runs on. |
| `default_port_range_end` | `9100` |  | Last port of that range. |
| `default_port_range_start` | `9000` |  | First port a run takes when its recipe names none, or the node holds the one it names. |
| `deploy_ready_timeout_seconds` | `900` |  | How long a run waits for its engine to report ready. |
| `docker_pull_stall_timeout_seconds` | `600` |  | Seconds of silence from an image pull, no bytes at all, before it is failed. A pull is retried up to three times. 0 turns the check off. |
| `engine_index_cache_ttl_seconds` | `3600` | `SPARK_PULSE_ENGINE_INDEX_CACHE_TTL_SECONDS` | How long a fetched engine index is cached. |
| `engine_indexes` | `["ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/index:latest"]` | `SPARK_PULSE_ENGINE_INDEXES` | OCI artifacts that list the published engine images. Set in the environment, the list is read-only in the UI. |
| `job_retention_days` | `7` |  | How long finished run records are kept. |
| `playground_enabled` | `false` | `SPARK_PULSE_PLAYGROUND_ENABLED` | Shows the Playground page and the Try it action on a live run. |
| `webui_port` | `8100` | `WEBUI_PORT` | Port the UI and API listen on. |
| `docker.cache_dirs` | `["~/.cache/vllm", "~/.cache/flashinfer", "~/.triton"]` |  | Directories under the operator's home that the engine caches live in, bound into every container. |
| `docker.cap_add` | the engine's own profile |  | Linux capabilities added to the container, in place of the engine's own profile. |
| `docker.devices` | the engine's own profile |  | Devices passed into the container, in place of the engine's own profile. |
| `docker.ipc_host` | the engine's own profile |  | Share the host's IPC namespace, in place of the engine's own profile. |
| `docker.keep_entrypoint` | `false` |  | Keep the image's own entrypoint instead of running the launch script as PID 1. Off, the engine's output is in the run log; on, it is not. Not offered on the Settings page. |
| `docker.memory_limit_gb` | `110.0` |  | Memory limit of an engine container in GB. `null` is no limit. |
| `docker.memory_swap_limit_gb` | `null` |  | Memory plus swap limit in GB. `null` is no limit. |
| `docker.network_host` | the engine's own profile |  | Use the host's network, in place of the engine's own profile. |
| `docker.nofile_limit` | `1048576` |  | Open file limit of an engine container. |
| `docker.pids_limit` | `4096` |  | Process limit of an engine container. |
| `docker.privileged` | `true` |  | Run engine containers privileged. |
| `docker.shm_size_gb` | `64` |  | Shared memory size in GB. |
| `docker.ulimits` | the engine's own profile |  | Ulimits of the container, in place of the engine's own profile. |
| `doctor.sweep_interval_seconds` | `600` |  | How often the health sweep reads every node's light checks. 0 is off, otherwise 60 to 86400. |
| `engines.<name>.enabled` | `true` |  | Whether an engine is offered. Whether its image exists is a separate check. |
| `image_registry.host` | empty, which is `control` |  | Where the registry runs: `control`, `off`, or a node id. `off` keeps none and every node pulls from upstream. |
| `memory.check_before_launch` | `true` |  | After the pull, ask each node again whether the memory the run claims is free; if not, drop the page cache and wait before failing with the numbers and the holders. |
| `memory.compact_before_launch` | `false` |  | Drop the page cache and compact memory on each node of a run just before its first rank starts. Skips a node another run is on. Never fails the run. |
| `memory.launch_wait_seconds` | `90` |  | How long that check waits, 0 to 3600. |
| `memory.lazy_nccl_communicators` | `false` |  | Experimental. Ranks of a multi-node run get `TORCH_DIST_USE_NCCL2=0`, so NCCL communicators are made lazily. |
| `memory.node_tuning` | empty |  | Which node clean-ups the doctor checks. Checking changes nothing; a node changes only when an operator applies one. |
| `memory.stall_event_ms` | `500` |  | A reclaim or compaction stall at least this long, 100 to 60000 ms, is a node event of its own. Needs the helper's eBPF probe. |
| `mod.network_policy` | `warn` |  | What a mod that reaches the network meets when a run resolves it: `allow`, `warn` or `deny`. |
| `models.download_on` | `control` |  | Where a download runs: `control`, `auto`, or `node:<id>`. |
| `models.narrow_after_start` | `false` |  | Lets a recipe's `keep_after_start` delete the files a run no longer reads once it is ready. |
| `models.replicate_via` | `auto` |  | How a model reaches a node from another: `auto`, `rsync` or `pull`. |
<!-- /generated:config-settings -->

<!-- generated:config-other -->
| Key | Default | Environment | What it does |
|---|---|---|---|
| `allowed_hosts` | empty |  | Extra `Host` names accepted while sign-in is off. Also read from `SPARK_PULSE_ALLOWED_HOSTS`, comma separated. |
| `auth_allow` | unset |  | Who may sign in: `subjects`, `emails`, `groups`. Unset admits anyone the provider authenticates. |
| `auth_enabled` | `false` | `SPARK_PULSE_AUTH_ENABLED` | Turns on sign-in with OpenID Connect. Read from the settings file and the environment only, never from the API. |
| `auth_group_claim` | `groups` |  | The claim of the identity token that carries group names. |
| `cors_allowed_origins` | empty |  | Browser origins allowed to call the API. Empty means this port on localhost. Never `*`. |
| `database_url` | empty | `SPARK_PULSE_DATABASE_URL` | A SQLAlchemy URL. Empty means SQLite under `~/.config/spark-pulse`. |
| `external_url` | empty |  | The address browsers reach this control plane at; set it behind a proxy so the sign-in redirect does not come from the `Host` header. |
| `mcp_enabled` | `true` | `SPARK_PULSE_MCP_ENABLED` | Mounts the MCP endpoint. |
| `mcp_path` | `/mcp` |  | Where the MCP endpoint is mounted. |
| `model_sources` | the Hugging Face Hub |  | Where models come from: a list of `{name, type, endpoint, token_secret}`. Edited on the Models page. |
| `oci_auto_update_enabled` | `false` | `OCI_AUTO_UPDATE_ENABLED` | Installs the collection updates the background check finds. Off, it only logs them. |
| `oci_auto_update_overwrite_local` | `false` | `OCI_AUTO_UPDATE_OVERWRITE_LOCAL` | Lets an update replace an installed recipe you changed locally. Off, it skips that recipe. |
| `oci_background_check_interval_seconds` | `900` | `OCI_BACKGROUND_CHECK_INTERVAL_SECONDS` | How often the leader checks for collection updates. |
| `oci_cache_ttl_seconds` | `300` | `OCI_CACHE_TTL_SECONDS` | How long a registry listing is cached. |
| `oidc_client_id` | empty |  | The client id registered with it. |
| `oidc_client_secret` | empty |  | The client secret. Kept in `secrets.json`, never returned by the API. |
| `oidc_provider_url` | empty |  | Your OpenID Connect provider. |
| `thread_pool_size` | `40` |  | Worker threads for synchronous request handlers. |
| `control_plane.advertise_url` | empty | `SPARK_PULSE_ADVERTISE_URL` | The `https://` address other replicas and agents reach this process at. Required in HA. |
| `control_plane.agent` | `auto` | `SPARK_PULSE_CONTROL_AGENT` | `auto` runs an agent for this machine and registers it as the control node; `off` is control-only. A spelling that is neither stops startup. Must be `off` on every replica in HA. |
| `image_registry.address` | empty |  | Address nodes reach it at. Empty detects it; it is never bound to every interface. |
| `image_registry.container_name` | `spark-pulse-registry` |  | Name of the registry container. |
| `image_registry.data_dir` | empty |  | Where the registry keeps its data. Empty means `~/.local/share/spark-pulse/registry`. |
| `image_registry.image` | `registry:3` |  | Image the registry runs. |
| `image_registry.mode` | `local` |  | `local` is a registry seeded on purpose; `proxy` is a pull-through cache. |
| `image_registry.port` | `5000` |  | Port of the registry. |
| `image_registry.ttl` | `0` |  | How long a blob lives in `proxy` mode. `0` never expires. |
| `image_registry.upstream` | `https://ghcr.io` |  | The registry a proxy caches, and where a node pulls from when the registry is off. |
| `kubernetes.hf_cache` | `pvc` |  | How the rendered run mounts the model cache: `pvc` or `hostPath`. |
| `kubernetes.hf_cache_claim` | `spark-pulse-hf-cache` |  | Name of the PersistentVolumeClaim, with `pvc`. |
| `kubernetes.hf_cache_path` | `/var/lib/spark-pulse/huggingface` |  | Path on the node, with `hostPath`. |
| `kubernetes.hf_token_secret` | `spark-pulse-hf-token` |  | Name of the Secret that holds the Hugging Face token. |
| `kubernetes.namespace` | `spark-pulse` |  | Namespace the rendered manifests name. |
<!-- /generated:config-other -->
