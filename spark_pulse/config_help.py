"""One line for every configuration key, for the reference page.

``scripts/generate-reference.py`` writes the configuration tables of
``docs/reference/configuration.md`` from ``config.yaml``, the Settings
allowlists in ``routers/settings.py`` and this file. A key with no line here
stops the generator, so a new setting is described where it is added. Nothing
here is read at run time.
"""

from __future__ import annotations

#: Keys the code reads that ``config.yaml`` does not carry, so the generator
#: lists them as well.
NOT_IN_CONFIG_YAML = (
    "allowed_hosts",
    "auth_allow",
    "auth_group_claim",
    "external_url",
    "control_plane.advertise_url",
    "kubernetes.namespace",
    "kubernetes.hf_cache",
    "kubernetes.hf_cache_claim",
    "kubernetes.hf_cache_path",
    "kubernetes.hf_token_secret",
    "image_registry.host",
)

#: A default the generator cannot read from the code, as it is shown.
DEFAULTS = {
    "docker.ipc_host": "the engine's own profile",
    "docker.network_host": "the engine's own profile",
    "docker.devices": "the engine's own profile",
    "docker.cap_add": "the engine's own profile",
    "docker.ulimits": "the engine's own profile",
    "image_registry.host": "empty, which is `control`",
    "allowed_hosts": "empty",
    "auth_allow": "unset",
    "auth_group_claim": "`groups`",
    "external_url": "empty",
    "control_plane.advertise_url": "empty",
    "kubernetes.namespace": "`spark-pulse`",
    "kubernetes.hf_cache": "`pvc`",
    "kubernetes.hf_cache_claim": "`spark-pulse-hf-cache`",
    "kubernetes.hf_cache_path": "`/var/lib/spark-pulse/huggingface`",
    "kubernetes.hf_token_secret": "`spark-pulse-hf-token`",
    "model_sources": "the Hugging Face Hub",
    "engines.<name>.enabled": "`true`",
}

HELP = {
    # Core
    "webui_port": "Port the UI and API listen on.",
    "job_retention_days": "How long finished runs, downloads, image pulls and scheduled deploys are kept.",
    "deploy_ready_timeout_seconds": "How long a run waits for its engine to report ready.",
    "docker_pull_stall_timeout_seconds": (
        "Seconds of silence from an image pull, no bytes at all, before it is "
        "failed. A pull is retried up to three times. 0 turns the check off."
    ),
    "thread_pool_size": "Worker threads for synchronous request handlers.",
    "log_level": "How much the process writes to its log: `debug`, `info`, `warning` or `error`. Read from the settings file and `SPARK_PULSE_LOG_LEVEL`, never from the API.",
    "default_port_range_start": "First port a run takes when its recipe names none, or the node holds the one it names.",
    "default_port_range_end": "Last port of that range.",
    "database_url": "A SQLAlchemy URL. Empty means SQLite under `~/.config/spark-pulse`.",
    "cors_allowed_origins": (
        "Browser origins allowed to call the API. Empty means this port on "
        "localhost. Never `*`."
    ),
    "allowed_hosts": "Extra `Host` names accepted while sign-in is off. Also read from `SPARK_PULSE_ALLOWED_HOSTS`, comma separated.",
    "external_url": "The address browsers reach this control plane at; set it behind a proxy so the sign-in redirect does not come from the `Host` header.",
    "agent_auto_update": "Keeps every connected node's agent on the shipped binary.",
    "update_check": "Asks PyPI whether a newer release is out, so the console can mark the version in its corner. Off, no request is made.",
    "self_update": "Lets the control plane upgrade itself, from the console's release dialog and `spark-pulse upgrade`. Off, both refuse.",
    "benchmarking_enabled": "Shows the Benchmarks page and the Benchmark action on a live run.",
    "playground_enabled": "Shows the Playground page and the Try it action on a live run.",
    "assistant_enabled": "Shows the assistant: a running model that answers about this installation and works it through the MCP tools, asking before a change that matters.",
    "assistant_model": "The model that answers in the assistant, by the name its run serves. Empty means the only running model that can use tools.",
    "assistant_approval": "When the assistant asks first. `risky`: before a change that can lose, add or set something; a check or a memory tidy runs unasked. `every`: before each change.",
    "assistant_memory": "Lets the assistant keep facts and preferences you tell it for later conversations.",
    # Sign-in and MCP
    "auth_enabled": "Turns on sign-in with OpenID Connect. Read from the settings file and the environment only, never from the API.",
    "auth_allow": "Who may sign in: `subjects`, `emails`, `groups`. Unset admits anyone the provider authenticates.",
    "auth_group_claim": "The claim of the identity token that carries group names.",
    "oidc_provider_url": "Your OpenID Connect provider.",
    "oidc_client_id": "The client id registered with it.",
    "oidc_client_secret": "The client secret. Kept in `secrets.json`, never returned by the API.",
    "mcp_enabled": "Mounts the MCP endpoint.",
    "mcp_path": "Where the MCP endpoint is mounted.",
    # Control plane
    "control_plane.agent": "`auto` runs an agent for this machine and registers it as the control node; `off` is control-only. A spelling that is neither stops startup. Must be `off` on every replica in HA.",
    "control_plane.advertise_url": "The `https://` address other replicas and agents reach this process at. Required in HA.",
    # Engines
    "default_engine": "The engine a recipe that names none runs on.",
    "engine_indexes": "OCI artifacts that list the published engine images. Set in the environment, the list is read-only in the UI.",
    "engine_index_cache_ttl_seconds": "How long a fetched engine index is cached.",
    "engines.<name>.enabled": "Whether an engine is offered. Whether its image exists is a separate check.",
    # Models
    "model_sources": "Where models come from: a list of `{name, type, endpoint, token_secret}`. Edited on the Models page.",
    "models.download_on": "Where a download runs: `control`, `auto`, or `node:<id>`.",
    "models.replicate_via": "How a model reaches a node from another: `auto`, `rsync` or `pull`.",
    "models.narrow_after_start": "Lets a recipe's `keep_after_start` delete the files a run no longer reads once it is ready.",
    # Containers
    "docker.privileged": "Run engine containers privileged.",
    "docker.memory_limit_gb": "Memory limit of an engine container in GB. `null` is no limit.",
    "docker.memory_swap_limit_gb": "Memory plus swap limit in GB. `null` is no limit.",
    "docker.shm_size_gb": "Shared memory size in GB.",
    "docker.pids_limit": "Process limit of an engine container.",
    "docker.nofile_limit": "Open file limit of an engine container.",
    "docker.cache_dirs": "Directories under the operator's home that the engine caches live in, bound into every container.",
    "docker.keep_entrypoint": "Keep the image's own entrypoint instead of running the launch script as PID 1. Off, the engine's output is in the run log; on, it is not. Not offered on the Settings page.",
    "docker.ipc_host": "Share the host's IPC namespace, in place of the engine's own profile.",
    "docker.network_host": "Use the host's network, in place of the engine's own profile.",
    "docker.devices": "Devices passed into the container, in place of the engine's own profile.",
    "docker.cap_add": "Linux capabilities added to the container, in place of the engine's own profile.",
    "docker.ulimits": "Ulimits of the container, in place of the engine's own profile.",
    # Memory
    "memory.compact_beside_runs": "Before a run's first rank starts, tidy a node another run is on when its memory has no unbroken block; the running model may pause.",
    "memory.compact_before_launch": "Drop the page cache and compact memory on each node of a run just before its first rank starts. Skips a node another run is on. Never fails the run.",
    "memory.check_before_launch": "After the pull, ask each node again whether the memory the run claims is free; if not, drop the page cache and wait before failing with the numbers and the holders.",
    "memory.launch_wait_seconds": "How long that check waits, 0 to 3600.",
    "memory.lazy_nccl_communicators": "Experimental. Ranks of a multi-node run get `TORCH_DIST_USE_NCCL2=0`, so NCCL communicators are made lazily.",
    "memory.guard": "What each node's agent does when its memory is about to run out: `warn` raises a node event (and keeps the series around it on the node), `off` turns the guard off, and `stop` (new, opt-in) also stops one of this product's runs on that node before the node freezes, only one this install started whose own growth explains the shortage (else it stops nothing and says why); the run goes to error and is not restarted. Runs created before `stop` is set are not covered until redeployed, and only runs created in `stop` mode are the kernel's first choice (OOM score +500). It works against memory that runs out over seconds, not memory taken at once. Each node keeps the mode it was given.",
    "memory.stall_event_ms": "A reclaim or compaction stall at least this long, 100 to 60000 ms, is a node event of its own. Needs the helper's eBPF probe.",
    "memory.node_tuning": "Which node clean-ups the doctor checks. Checking changes nothing; a node changes only when an operator applies one.",
    "doctor.sweep_interval_seconds": "How often the health sweep reads every node's light checks. 0 is off, otherwise 60 to 86400.",
    "mod.network_policy": "What a mod that reaches the network meets when a run resolves it: `allow`, `warn` or `deny`.",
    # Image registry
    "image_registry.host": "Where the registry runs: `control`, `off`, or a node id. `off` keeps none and every node pulls from upstream.",
    "image_registry.mode": "`local` is a registry seeded on purpose; `proxy` is a pull-through cache.",
    "image_registry.port": "Port of the registry.",
    "image_registry.address": "Address nodes reach it at. Empty detects it; it is never bound to every interface.",
    "image_registry.upstream": "The registry a proxy caches, and where a node pulls from when the registry is off.",
    "image_registry.container_name": "Name of the registry container.",
    "image_registry.image": "Image the registry runs.",
    "image_registry.ttl": "How long a blob lives in `proxy` mode. `0` never expires.",
    "image_registry.data_dir": "Where the registry keeps its data. Empty means `~/.local/share/spark-pulse/registry`.",
    # OCI
    "oci_auto_update_enabled": "Installs the collection updates the background check finds. Off, it only logs them.",
    "oci_auto_update_overwrite_local": "Lets an update replace an installed recipe you changed locally. Off, it skips that recipe.",
    "oci_cache_ttl_seconds": "How long a registry listing is cached.",
    "oci_background_check_interval_seconds": "How often the leader checks for collection updates.",
    # Kubernetes
    "kubernetes.namespace": "Namespace the rendered manifests name.",
    "kubernetes.hf_cache": "How the rendered run mounts the model cache: `pvc` or `hostPath`.",
    "kubernetes.hf_cache_claim": "Name of the PersistentVolumeClaim, with `pvc`.",
    "kubernetes.hf_cache_path": "Path on the node, with `hostPath`.",
    "kubernetes.hf_token_secret": "Name of the Secret that holds the Hugging Face token.",
}
