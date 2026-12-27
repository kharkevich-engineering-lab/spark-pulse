---
title: Engine spec format
description: What an engine index and an engine.yaml hold, every field with its type, default and meaning, how a spec picks its renderer, and a worked example.
---

An engine spec says which image runs an engine, how to start it, which ports and endpoints it uses and what it claims to do. It is the data half of an engine. A renderer, chosen from the spec, turns it into a launch command. How the layer works is in [Engines and the registry](../architecture/engines.md). What an operator sees is in [Engines and images](../guide/engines.md).

Nothing about an engine ships with Spark Pulse. Specs come from engine indexes, and adding an engine or a variant is a change to an index. No release is needed.

## The engine index

An index is an OCI artifact named in the `engine_indexes` setting, one reference per entry. A local directory or file path works too. It carries one `index.yaml`:

```yaml
apiVersion: spark-pulse.io/v1
kind: EngineIndex
engines:
  - id: vllm-default
    engine: vllm
    variant: default
    version: 0.1.0
    image: ghcr.io/example/engines/vllm
    tag: "ghcr.io/example/engines/vllm:0.1.0"
    digest: sha256:0000000000000000000000000000000000000000000000000000000000000000
    available: true
    legacy_tags: [vllm-node]
    spec: {}                     # a full engine.yaml
```

| Field | Type | Meaning |
|---|---|---|
| `apiVersion`, `kind` | string | `kind` must be `EngineIndex` when present. Any other kind is ignored. |
| `engines` | list | One entry per engine and variant. A non-mapping entry is skipped. |
| `engines[].spec` | mapping | A full [engine spec](#engine-spec-fields). It may be left out. |
| `engines[].engine`, `variant`, `version`, `image` | string | Used when `spec` is empty, which makes a minimal spec. Without `engine` the entry is skipped. |
| `engines[].tag`, `digest`, `description`, `legacy_tags` | | Fill the spec's own field when the spec leaves it empty. `tag` may be the whole `image:version` reference. The spec gets the bare tag. |
| `engines[].available` | bool | Always wins over the spec. `false` means the image was never published. |

An entry that does not validate is skipped with a warning and the rest of the index still loads. A spec that names its image by tag and has no `digest` is loaded, with a warning that the registry can move the tag.

### Merging and caching

The registry reads the indexes in the order `engine_indexes` lists them. A later index replaces an earlier entry with the same `engine/variant`. The fetched index is cached on disk under `~/.cache/spark-pulse/engines`. A restart serves that copy, with or without a network. A copy older than `engine_index_cache_ttl_seconds` (default 3600) is refreshed in the background, and a failed fetch is tried again no sooner than a minute later. The Engines page and `POST /api/engines/refresh` refresh on demand. Until the first fetch lands there are no engines.

Simulation reads one fixed index, the `engine.yaml` files in `spark_pulse/mock/engines/`, and never the network.

No JSON schema is published for engine specs. The model is `EngineSpec` in `spark_pulse/engines/base.py`, and the tables below follow it. A spec may carry fields this version does not know. They are kept and ignored, so an index can run ahead of the control plane.

## Engine spec fields

An engine spec is one YAML mapping. Only `engine` is required.

| Field | Type | Default | Meaning |
|---|---|---|---|
| `schema_version` | string | `"1"` | Version of this format. |
| `engine` | string | none | The engine's name, such as `vllm`. Required. |
| `variant` | string | `default` | One image of the engine. A recipe pins one as `engine: sglang/inkling-2-mini`. `engine/variant` is the spec's key. |
| `description` | string | empty | One sentence for the Engines page. |
| `image` | string | empty | The repository, without a tag. Empty for an engine that is only a download. |
| `version` | string | `0.0.0` | The image build. It is the tag when `tag` is not set. |
| `framework_version` | string | empty | The serving framework inside the image, such as the vLLM release. It is not the image build. Plan time checks it against what the launch flags need, and a launch with a framework that is too old is refused. With it empty the check is skipped with a warning. |
| `tag` | string | none | The tag, when it is not `version`. A value with a `/` is taken as a whole reference. |
| `digest` | string | none | `sha256:…`. When set, the image is pulled as `repo@digest` and the tag is not used. |
| `legacy_tags` | list of string | `[]` | The `container:` tags of version 1 recipes that this spec answers to, such as `vllm-node`. |
| `available` | bool | `true` | `false` lists the engine but does not offer it. |
| `arch` | list of string | `[linux/arm64]` | The image's platforms. A node of another platform is refused at plan time. Forced to `[]` when there is an `artifacts` build and no `image`. |
| `gpu_arch` | list of string | `[]` | The GPU architectures the image was built for, such as `12.1a`. |
| `artifacts` | mapping | `{}` | Builds for nodes that run no container, by platform. See [artifacts](#artifacts). |
| `sources` | mapping | `{}` | What the image was built from: base images, repositories and refs, wheel versions. Provenance for people. Nothing reads it to run an engine. |
| `build_args` | mapping | `{}` | Build arguments of the image. Provenance as well. |
| `runtime` | mapping | see below | How to start and reach the engine. |
| `capabilities` | mapping | see below | What the engine claims to do. |
| `verified` | list | `[]` | Runs someone recorded. |
| `source` | string | the index it came from | Set by the registry. It is not written in a spec. |

The image reference the registry resolves is `image@digest` with a digest, otherwise `image:tag`, where `tag` falls back to `version`.

### runtime

| Field | Type | Default | Meaning |
|---|---|---|---|
| `renderer` | string | none | Which renderer speaks this engine's command line: `vllm`, `sglang`, `llama-cpp`, `trtllm`, `modular-max`, `atlas`, `tensorfold` or `solo`. See [Which renderer runs a spec](#which-renderer-runs-a-spec). |
| `serve` | string | empty | The serve command, such as `vllm serve`. |
| `model_arg` | string | `positional` | How the model reaches the command: `positional`, a flag such as `-hf`, or `none` for an engine that has its model in it. |
| `param_flags` | mapping | `{}` | Maps a recipe parameter to the flag that carries it, such as `max_model_len: --max-model-len`. A parameter with no entry is not passed. |
| `extra_args` | list of string | `[]` | Fixed arguments for the spec-driven renderer, placed after the model and the mapped parameters and before the recipe's own. |
| `python` | string | none | The Python version inside the image. Informational: nothing reads it. |
| `workdir` | string | none | The directory the launch starts in. A spec-driven engine gets a `cd` line in its launch script. The renderers with a class of their own start where they always did. |
| `site_packages` | string | none | Where the image keeps Python packages. Informational: nothing reads it. |
| `readiness` | string | `/health` | The path polled until the engine answers. A run is `running` only after that. |
| `models_endpoint` | string | none | The path that lists served models. |
| `metrics` | string | none | The path of the Prometheus metrics, or null for an engine with none. See [Engine metrics](../engine-metrics.md). |
| `ports.api` | integer | `8000` | The port the API listens on, on rank zero. A recipe's port is a preference. The planner moves it when it is taken. |
| `ports.rendezvous` | integer | none | The port ranks meet on, for an engine that forms a rendezvous. |
| `ports.rpc` | integer | none | The port each worker listens on, for an engine whose workers serve. Only llama.cpp's RPC backend does that. |
| `cache_mounts` | list of string | `[]` | Host cache directories bound into the container. See below. |
| `env` | mapping | `{}` | Environment variables for every rank. |
| `container` | mapping | see below | The container's resource profile. |
| `multi_node` | mapping | see below | How the engine spans nodes. |

A cache mount is a path under the operator's home, written with `~/`. Only a named directory under `~/.cache` is accepted, and `~/.triton`, `~/.tilelang` and `~/tiktoken_encodings`. `~/.cache` itself, a name that says credentials, anything with `..` and Spark Pulse's own state are dropped with a warning, and the spec stays usable. The planner adds `HF_HOME` itself.

#### runtime.container

| Field | Type | Default | Meaning |
|---|---|---|---|
| `privileged` | bool | `false` | Run privileged. |
| `ipc_host` | bool | `false` | Share the host's IPC namespace. |
| `network_host` | bool | `false` | Use the host's network. |
| `shm_size_gb` | integer | none | Shared memory size. |
| `devices` | list of string | `[]` | Host devices passed into the container, such as `/dev/infiniband`. |
| `cap_add` | list of string | `[]` | Linux capabilities to add. |
| `ulimits` | mapping | `{}` | Limits by name, as `soft:hard`, such as `nofile: "1048576:1048576"`. |
| `keepalive` | string | `sleep infinity` | The container's own command. The engine is started inside it. |

The engine runs as the operator and not as root.

#### runtime.multi_node

| Field | Type | Default | Meaning |
|---|---|---|---|
| `style` | string | `none` | How ranks find each other. `llama-rpc` and `tensorfold` select a renderer and a dialect. The others (`torchrun` for vLLM, `sglang`, `none`) are labels: the engine's own renderer decides how it spans nodes. A spec-driven engine with a style this version does not render stays on one node. |
| `extra_args` | list of string | `[]` | Arguments added to the command by the SGLang, llama.cpp (head) and TensorFold renderers. |

### capabilities

| Field | Type | Default | Meaning |
|---|---|---|---|
| `solo` | bool | `true` | Runs on one node. |
| `cluster` | bool | `false` | Renders for two nodes. |
| `mesh` | bool | `false` | Renders for three or four nodes. Four is the most any engine may claim. |
| `mods` | bool | `false` | Accepts mods. |
| `pr_mods` | bool | `false` | Accepts mods that are pull-request patches. |
| `serves` | list of string | `[]` | What a run of this engine can serve: `chat`, `embedding`, `image`, `video`, `speech`, `transcription`, `music`, `decision`. Empty means the renderer's own set, which is `chat`. A list replaces that set, it does not add to it. A recipe whose `serves` is outside the set is refused at plan time. |

The size flags are claims that the engine renders and is documented for that size. They are not claims that anyone ran it. `verified` is where a run is recorded.

### verified

Each entry records one run.

| Field | Type | Default | Meaning |
|---|---|---|---|
| `nodes` | integer | none | How many nodes took part. Required. |
| `model` | string | none | The model that was served. Required. |
| `date` | string | none | When, as `YYYY-MM-DD`. Required. |
| `tp`, `pp` | integer | none | Tensor and pipeline parallel size. |
| `notes` | string | empty | What was checked. |

### artifacts

A Mac runs no container, so a spec may name a build for it. The key is a platform, and only `darwin/arm64` is read. Another key is dropped with a warning. A build that does not validate is dropped too, and the rest of the spec stays.

| Field | Type | Default | Meaning |
|---|---|---|---|
| `kind` | string | `archive` | `archive` is a gzipped tar the node downloads. `system` is a program that is part of the node's own system and is not fetched. |
| `url` | string | empty | An `https://` address with no login in it. Required for an archive. |
| `sha256` | string | empty | Lowercase hex of the archive. The agent checks it before it unpacks. Required for an archive. |
| `size` | integer | `0` | The archive's size in bytes. Required for an archive. |
| `entry` | string | none | The program's path inside the archive, or for `system` the name the agent knows it by (`apple-model`). It may not contain `.` or `..`. |

## Which renderer runs a spec

The registry asks four questions in order and takes the first answer.

1. `runtime.renderer`, when set. A name this version does not have is an error that names it and lists the ones it has.
2. The class registered for the engine's name: `vllm`, `sglang`, `llama-cpp`, `trtllm`, `modular-max`, `atlas`, `tensorfold`.
3. The class that `runtime.multi_node.style` implies: `llama-rpc` or `tensorfold`.
4. Otherwise the spec-driven solo renderer, which builds the launch from `serve`, `model_arg`, `param_flags` and `extra_args`. It refuses more than one node at plan time.

So a new single-node engine needs only its spec, and a fork of vLLM sets `renderer: vllm`.

## A worked example

A single-node engine for a speech model the index adds. No renderer is named and no class matches, so the spec-driven renderer runs it.

```yaml
schema_version: "1"
engine: example-tts
variant: default
description: A text-to-speech server with an OpenAI-style speech endpoint.
image: registry.example.com/engines/example-tts
version: 0.1.0
digest: sha256:0000000000000000000000000000000000000000000000000000000000000000
arch: [linux/arm64]
gpu_arch: ["12.1a"]

runtime:
  workdir: /app
  serve: example-tts serve
  model_arg: positional
  readiness: /health
  models_endpoint: /v1/models
  metrics: null
  ports: {api: 8002}
  cache_mounts: [~/.cache/huggingface]
  env:
    HF_HUB_OFFLINE: "1"
  container:
    privileged: true
    ipc_host: true
    network_host: true
  multi_node:
    style: none
  param_flags:
    port: --port
    host: --host

capabilities: {solo: true, cluster: false, mesh: false, serves: [speech]}
verified:
  - {nodes: 1, model: example/tts-1b, date: "2026-01-15", notes: "speech request returned audio"}
```

Check it with the model Spark Pulse itself uses:

```bash
python -c "import yaml, sys; from spark_pulse.engines.base import EngineSpec; print(EngineSpec.model_validate(yaml.safe_load(open(sys.argv[1]))).image_ref)" engine.yaml
```

For more, read the files in `spark_pulse/mock/engines/`: `vllm.yaml` spans nodes, `llama-cpp-prism.yaml` spans them over RPC and `ace-step.yaml` is a solo engine for music.
