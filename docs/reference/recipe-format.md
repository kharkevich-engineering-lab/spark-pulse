---
title: Recipe format
description: Every field of a Spark Pulse recipe, version 1 and version 2, with defaults, one example of each, the rules for mods, and what is compatible with spark-vllm-docker.
---

A recipe says what to run: a model, an engine and how to start it. It is a YAML file. Two versions are read, and `recipe_version` says which: absent or `"1"` is version 1, `"2"` is version 2. Both stay valid. Check a file with:

```bash
spark-pulse recipes validate my-recipe.yaml  # exit 1 when invalid; --json for tools
```

The published schemas are `spark_pulse/schemas/recipe-v1.schema.json` and `recipe-v2.schema.json`, and `recipe.schema.json` accepts either. The Recipes page, `POST /api/custom-files/recipes/validate` and MCP's `validate_recipe` run the same check.

## Where recipes come from

| Source | Where | Id |
|---|---|---|
| Bundled | the package | `bundled/<name>` |
| Yours | `~/.config/spark-pulse/custom-recipes/` | `custom-<name>` |
| A collection | `~/.config/spark-pulse/recipes/`, installed from an OCI registry | `oci-<name>` |

## Which version to write

- **Version 1** is the [spark-vllm-docker](https://github.com/eugr/spark-vllm-docker) shape: a `vllm serve` command template and a container tag. A recipe from that project runs here as it is. It serves chat only.
- **Version 2** separates what a run wants (the `params`) from how each engine starts (`engines`), so one recipe can run on vLLM and SGLang, and it can serve more than chat. Write version 2 for anything new.

## Version 1

Required: `name`, `container`, `command`. Anything else you add is kept.

<!-- generated:recipe-v1-fields -->
| Field | Type | Required | Default | What it is |
|---|---|---|---|---|
| `recipe_version` | `1` |  |  | Schema version. Absent means "1". |
| `name` | string | yes |  | Human-readable name for this recipe. |
| `container` | string | yes |  | Container image name to use (e.g. vllm-node, vllm-node-mxfp4). |
| `command` | string | yes |  | vLLM serve command template with {placeholder} interpolation. |
| `description` | string |  |  | Short description of what this recipe does. |
| `model` | string |  |  | HuggingFace model id (e.g. org/model-name). |
| `cluster_only` | boolean |  |  | This recipe requires more than one node. |
| `serves` | `chat` |  |  | What the recipe serves. A v1 command is a verbatim vLLM line nothing rewrites, so v1 serves chat only; declare another kind in v2. |
| `solo_only` | boolean |  |  | This recipe can only run on a single node. |
| `build_args` | list of strings |  |  | Extra build arguments for upstream build-and-copy.sh. |
| `mods` | list of strings |  |  | Mod names or paths to apply before serving. |
| `defaults` | mapping |  |  | Default CLI-overridable settings for the serve command. |
| `defaults.port` | number |  |  | Listen port for the OpenAI-compatible endpoint. |
| `defaults.host` | string |  |  | Host address to bind (e.g. 0.0.0.0). |
| `defaults.tensor_parallel` | number |  |  | Tensor-parallel degree. |
| `defaults.pipeline_parallel` | number |  |  | Pipeline-parallel degree. |
| `defaults.gpu_memory_utilization` | number |  |  | Fraction of GPU memory to use (0.0-1.0). |
| `defaults.max_model_len` | number |  |  | Maximum context length. |
| `defaults.max_num_batched_tokens` | number |  |  | Maximum tokens per batch. |
| `defaults.max_num_seqs` | number |  |  | Maximum concurrent sequences. |
| `env` | mapping |  |  | Environment variables to pass into the container. |
<!-- /generated:recipe-v1-fields -->

`command` is read as written, with these placeholders filled from the run's parameters: `{port}` (8000 if none), `{host}` (`0.0.0.0`), `{tensor_parallel}`, `{gpu_memory_utilization}` and `{max_model_len}`. `container` is an image tag: the engine registry maps `vllm-node` and the other upstream tags to the engine that claims them, and an unclaimed tag falls back to the engine's default image with a warning. `build_args` is kept for upstream's `build-and-copy.sh`; it builds no image here.

```yaml
name: Qwen3.8-27B (vLLM)
description: Dense 27B in bf16 on one node.
container: vllm-node
model: Qwen/Qwen3.8-27B
solo_only: true
mods:
  - mods/fix-chat-template
defaults:
  port: 8000
  host: 0.0.0.0
  tensor_parallel: 1
  gpu_memory_utilization: 0.85
  max_model_len: 32768
env:
  VLLM_USE_DEEP_GEMM: "0"
command: |
  vllm serve Qwen/Qwen3.8-27B \
    --host {host} --port {port} \
    --tensor-parallel-size {tensor_parallel} \
    --gpu-memory-utilization {gpu_memory_utilization} \
    --max-model-len {max_model_len}
```

## Version 2

Required: `recipe_version`, `name`, `model`. Unknown top-level keys are kept, and `params` takes any key beyond the ones listed; each engine decides what it does with them.

<!-- generated:recipe-v2-fields -->
| Field | Type | Required | Default | What it is |
|---|---|---|---|---|
| `recipe_version` | `2` | yes |  | Schema version. Must be "2" for this format. |
| `name` | string | yes |  | Human-readable name for this recipe. |
| `model` | string | yes |  | Default model id (HuggingFace repo id or local path). |
| `description` | string |  |  | Short description of what this recipe does. |
| `engine` | string |  |  | Preferred engine name (e.g. vllm, sglang), or an exact variant as engine/variant (e.g. sglang/inkling-2-mini). |
| `variant` | string |  |  | The engine variant (image) this recipe pins, as engine/variant in `engine` writes it. |
| `serves` | `chat` or `embedding` or `image` or `video` or `speech` or `transcription` or `music` or `decision` |  | `chat` | What the recipe serves: the kind of endpoint its engine exposes. |
| `constraints` | mapping |  |  | Topology constraints enforced at plan time. |
| `constraints.solo_only` | boolean |  |  | This recipe can only run on a single node. |
| `constraints.cluster_only` | boolean |  |  | This recipe requires more than one node. |
| `constraints.min_nodes` | integer |  |  | Minimum number of nodes required. |
| `params` | mapping |  |  | Engine-neutral parameters. Each engine maps these onto its own flags. |
| `params.port` | integer |  |  | Listen port for the OpenAI-compatible endpoint. |
| `params.host` | string |  |  | Host address to bind (e.g. 0.0.0.0). |
| `params.tensor_parallel` | integer |  |  | Tensor-parallel degree. |
| `params.pipeline_parallel` | integer |  |  | Pipeline-parallel degree. |
| `params.gpu_memory_utilization` | number |  |  | Fraction of GPU memory to use. |
| `params.max_model_len` | integer |  |  | Maximum context length. |
| `params.max_num_batched_tokens` | integer |  |  | Maximum tokens per batch. |
| `params.max_num_seqs` | integer |  |  | Maximum concurrent sequences. |
| `engines` | mapping |  |  | Per-engine overrides. The keys are engine names; a recipe runs only on the engines it lists (plus the generic path when it lists none). |
| `engines.<engine>.image` | string |  |  | Container image override. Defaults to the engine's own image. |
| `engines.<engine>.mods` | list of strings |  |  | Engine mods to apply before serving (vLLM only today). |
| `engines.<engine>.env` | mapping |  |  | Extra environment variables for the container. |
| `engines.<engine>.args` | string or list of strings |  |  | Engine-specific argument tail. May reference {params} placeholders. |
| `engines.<engine>.command` | string |  |  | Full command template for this engine, bypassing rendering. |
| `engines.<engine>.memory_gib` | number |  |  | What a run on this engine takes from a node while it serves, in GiB (2^30 bytes), at its peak. |
| `engines.<engine>.stages` | list of objects |  |  | Per-stage settings for an engine built of stages, in stage order; only vllm-omni takes it. |
| `engines.<engine>.stages[].gpu_memory_utilization` | number |  |  |  |
| `downloads` | list of objects |  |  | Other Hugging Face repositories a run needs on its nodes beside `model`. |
| `downloads[].repo` | string | yes |  | The repository id, as owner/name. |
| `downloads[].patterns` | list of strings |  |  | Which files of the repository to download, as globs (the same as a download's `allow_patterns`). |
| `loras` | list of objects |  |  | The LoRAs a run of this recipe can apply, one per request. |
| `loras[].name` | string | yes |  | What a request calls the LoRA, and the last part of its path in the container. |
| `loras[].repo` | string | yes |  | The repository id, as owner/name. |
| `loras[].file` | string |  |  | The file of the repository that is the LoRA, as a relative path. |
| `loras[].files` | mapping |  |  | In place of `file`, for a LoRA that is one file per transformer of the model, as Wan 2.2's high- and low-noise pair is: the file for each, keyed by the engine's name for that transformer (`transformer`, `transformer_2`). |
| `loras[].engines` | list of strings |  |  | The engines of this recipe the LoRA is offered on, which is where it was tried. |
| `loras[].trigger` | string |  |  | What a prompt has to say for the LoRA to act. Empty or absent when it needs nothing. |
| `loras[].scale` | number |  |  | The strength its authors made it for. 1.0 when absent. |
| `keep_after_start` | list of strings |  |  | DESTRUCTIVE. The files of `model` a run still reads once it has started, as globs (the same as a download's `allow_patterns`). |
| `command` | string |  |  | Escape hatch: a full command template. Pins the recipe to one engine, so `engine` is required alongside it. |
<!-- /generated:recipe-v2-fields -->

`engines.<engine>` is keyed by the bare engine name. Any key beyond those listed is kept and passed to that engine.

```yaml
recipe_version: "2"
name: Qwen3-Embedding-4B
description: Text embeddings on one node, with a repository the run also reads.
model: Qwen/Qwen3-Embedding-4B
engine: vllm
serves: embedding
constraints:
  solo_only: true
params:
  host: 0.0.0.0
  port: 8001
  gpu_memory_utilization: 0.2
  max_model_len: 8192
downloads:
  - repo: Qwen/Qwen3-Embedding-0.6B
    patterns: ["*.json", "*.safetensors"]
keep_after_start:
  - "*.json"
  - "model-*.safetensors"
engines:
  vllm:
    image: vllm-node
    mods: [mods/fix-chat-template]
    env:
      VLLM_LOGGING_LEVEL: INFO
    args: --enable-prefix-caching
    memory_gib: 24
```

### Which engine runs it

- `engine` names the preferred engine, or an exact variant as `engine/variant` (`sglang/inkling-2-mini`), which sets `variant` as well. Omitted, the configured `default_engine` runs it ([Configuration](configuration.md)). A deploy that names another engine or variant wins.
- When `engines` lists engines, `engine` must be one of them, and a recipe runs on those only. With no `engines` block it runs on the engine `engine` names, or the default engine, rendered from `params`.
- `command` is a full command template that bypasses rendering. It pins the recipe to one engine, so `engine` is required beside it.
- `model: none` is for an engine that carries its model inside its image. It is written out so a forgotten model is still an error.

### `serves`

`serves` is the kind of endpoint the run exposes: `chat` (the default), `embedding`, `image`, `video`, `speech` (text to speech), `transcription` (speech to text), `music` or `decision`. One value, because an engine process starts as one kind. The plan checks it against the engine's claim and refuses a recipe the engine cannot serve: `embedding` and `transcription` run on vLLM, the others on an engine whose spec claims the kind (`capabilities.serves`). A benchmark runs against the kinds it has a driver for. Version 1 recipes serve chat only.

### Nodes and topology

`constraints` is checked when the run is planned. `solo_only` refuses a run on more than one node, `cluster_only` refuses fewer than two, and `min_nodes` refuses fewer than that many. A version 1 recipe writes `solo_only` and `cluster_only` at the top level. `params.tensor_parallel` and `params.pipeline_parallel` set the degrees. Which nodes a run lands on is the request's `nodes` and the planner's decision, not the recipe's.

```yaml
recipe_version: "2"
name: Qwen3.8-235B across two nodes
model: Qwen/Qwen3.8-235B-A22B
engine: vllm
constraints:
  cluster_only: true
  min_nodes: 2
params:
  tensor_parallel: 2
  max_model_len: 65536
engines:
  vllm:
    args: --enable-expert-parallel
```

### Ports

`params.port` is a preference. The planner moves it when the node already holds that port. A `port` in a deploy request is a pin: it is kept as asked.

### `downloads` and `keep_after_start`

`downloads` lists other Hugging Face repositories a run reads beside `model`: a draft model, an embedding model, a tokenizer. A deploy that finds one missing offers the download and waits for all of it, and engines find them in the Hugging Face cache like the model. `patterns` are globs like a download's `allow_patterns`; leave it out for the whole repository.

`keep_after_start` is destructive and does nothing unless `models.narrow_after_start` is on ([Configuration](configuration.md#models)). The files of `model` that match none of its globs are deleted from the run's nodes and the control node after a run of this recipe has been ready once. It suits an engine that reads the large files only at a node's first start. If the engine needs the deleted files again, the whole model downloads again. It applies to `model` only, never to `downloads`, and an empty list is refused. Leave the key out to keep every file.

### `loras`

`loras` lists the LoRAs a run can apply, one per request:

```yaml
loras:
  - name: retroanime
    repo: krea/Krea-2-LoRA-retroanime
    file: retroanime.safetensors
    trigger: Purple retro anime style
    scale: 1.0
```

Each is said once. The control plane downloads `file` of `repo` with the model, as it does a repository `downloads` names, and copies it to the run's nodes. Before the engine starts, every rank's container gets `/loras/<name>`: a link to the file in the Hugging Face cache and an `adapter_config.json` read from the file's own header, which is the directory vLLM and vLLM-Omni take a LoRA as. Nothing is written into the cache, and no mod is involved. A LoRA whose file is missing, or is not a LoRA, fails the start and says which. SGLang Diffusion reads the file itself, in more layouts than a config describes, so there the container gets the link alone and the file is not opened. A run on a Mac has no container, so it gets no LoRAs, and the Preview says so.

The recipe's page and the run's **Overview** list them, and the Preview names them before you deploy: the path a request names, the trigger its prompt has to carry, and the scale. A recipe and a run carry the same list over the API (`loras`, each with its `path`), so a client can offer them. A request to vLLM-Omni then looks like this:

```json
{"model": "krea/Krea-2-Turbo", "prompt": "A deer in a forest. Purple retro anime style",
 "lora": {"name": "retroanime", "path": "/loras/retroanime", "scale": 1.0}}
```

SGLang Diffusion is told by a call instead, and uses that LoRA for every request until the next call:

```bash
curl -X POST http://<node>:<port>/v1/set_lora -H 'Content-Type: application/json' \
  -d '{"lora_nickname": "retroanime", "lora_path": "/loras/retroanime/adapter_model.safetensors", "strength": 1.0}'
```

`POST /v1/unmerge_lora_weights` ends it. A client does not have to know which engine it talks to: on a plan and on a run each LoRA carries `use`, which is either `request`, the fields to add to the request's body, or `call` and `off`, the path and body of the two calls. Applying a LoRA there costs memory beside the model: Qwen-Image-2512 took 62 GiB of a node before the first one and 92 GiB after.

Two more fields, for what one file on every engine does not cover:

```yaml
loras:
  - name: lightning
    repo: lightx2v/Wan2.2-Lightning
    files:
      transformer: Wan2.2-T2V-A14B-4steps-lora-rank64-Seko-V2.0/high_noise_model.safetensors
      transformer_2: Wan2.2-T2V-A14B-4steps-lora-rank64-Seko-V2.0/low_noise_model.safetensors
    engines: [sglang-diffusion]
```

- `engines` names the engines of the recipe a LoRA is offered on. A file suits an engine or does not, and that is found by trying it: Qwen-Image-2512's LoRAs work on SGLang Diffusion and fail a request on vLLM-Omni. A plan on an engine the LoRA does not name leaves it out. Without the field it is offered on every engine. Its files are downloaded either way.
- `files`, in place of `file`, is for a LoRA that is one file for each transformer of the model, keyed by the engine's name for the transformer. The container gets `/loras/<name>/<key>.safetensors` for each, and `use.call` sets them together. Only an engine that is told by a call takes one; a plan on another leaves it out and says so in a warning.

What a LoRA costs an engine in memory is that engine's `memory_gib`: write the figure a run holds with a LoRA set.

A name is unique in the list, since a request picks by it. `file` is a path inside the repository and cannot climb out of it. It is written as the repository names it, spaces and brackets included (`"[FLUX.2.Klein]FilmStill_Redmond.safetensors"`, quoted in YAML because of the bracket); a `*` or a `?` is refused. A run asked to serve another model than the recipe's gets none of them. Whether the engine can apply a LoRA to this model is the engine's: spark-pulse makes the files ready and does not check that.

### Environment

Version 1 writes `env` at the top level. Version 2 writes `engines.<engine>.env`. Both are variables for the engine's container. A variable whose name looks like a credential is redacted in a plan. The Hugging Face token is not written in a recipe: the run hands it to rank zero from the stored secret.

### Memory

For an engine that maps no memory fraction (an image or video server), `engines.<engine>.memory_gib` is what a run takes from a node at its peak, so the memory check can refuse a first run that cannot fit. Once a run has been seen holding more, that figure is used instead. For `vllm-omni`, `engines.<engine>.stages` sets each stage's `gpu_memory_utilization` as a share of the whole device; together they cannot pass 1, and `memory_gib` wins when both are written. Do not also write `--stage-overrides` in `args`.

## Mods

A mod is a directory with a `run.sh` that patches the container before the engine starts: a file into site-packages, a chat template dropped into the working directory. Name it in `mods` (version 1) or `engines.vllm.mods` (version 2; vLLM only today). Applying a mod is not an API call.

Where it lives: `~/.config/spark-pulse/custom-mods/<name>/`. The recipe names it `mods/<name>`, `<name>` or `custom-<name>`; the name is one plain directory name, never a path. Create one with `PUT /api/custom-files/mods/custom/<name>`, whose body is the files by name, `{"run.sh": "..."}` (MCP: `save_custom_mod`).

How it runs:

- Every file of the directory is copied into each rank's container, then `bash run.sh` runs there as **root**, from the mod's own directory, with `WORKSPACE_DIR` set to the image's working directory. Files a mod drops there are named by bare name (`--chat-template unsloth.jinja`).
- Every rank runs the same mods, before the engine starts. A non-zero exit fails the run and names the mod.
- The engine itself runs as the operator, not root.

What is refused before anything is pulled:

- No `run.sh`, a mod over 50 MB, and a symlink that leads out of the mod.
- A dangerous pattern in any text file of the mod: `rm -rf /`, `mkfs`, `reboot`, `shutdown -h`, `dd if=/dev/...`.

What is warned about: `sudo`, and network access (`curl`, `wget`, `pip install`, `apt`, `yum`, `dnf`). The setting `mod.network_policy` decides what a network call meets: `allow` says nothing, `warn` (the default) warns, `deny` refuses the run ([Configuration](configuration.md#mods)).

## Compatible with spark-vllm-docker

| | |
|---|---|
| **Recipes** | A version 1 recipe from spark-vllm-docker runs here. The command, container tag, `defaults`, `env`, `mods`, `solo_only` and `cluster_only` mean what they mean there. A recipe written for this product in version 1 runs there too. Version 2 is ours: upstream does not read it. |
| **Mods** | The same layout: a directory with a `run.sh`, which receives `WORKSPACE_DIR`. |
| **Engine images** | The upstream image tags resolve to their engines. |
| **Not the same** | Spark Pulse starts ranks through an agent on each node, not an SSH loop, so the cluster behaviour is its own. Spark Pulse reads no checkout of the upstream repository: bundled recipes, collections and your own are the only sources. |
