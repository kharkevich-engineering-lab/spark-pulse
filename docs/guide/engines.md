# Engines and images

An **engine** is a plugin plus a published container image. The plugin knows how to render a launch command, which ports the engine listens on, how to tell when it is ready and where its metrics are. The image is what actually runs.

Which engines exist is the engine index's answer, not the control plane's: the default index publishes `vllm`, `sglang`, `llama-cpp`, `trtllm`, `modular-max`, `atlas` and `tensorfold` for language models, `sglang-diffusion` and `vllm-omni` for pictures and video, `vllm-omni` again for speech and music, and `ace-step` for music, and adding one is a change to the index rather than a release. A recipe names an engine (or an exact variant, `engine: sglang/inkling-2-mini`), or takes the configured default. An engine can have several **variants** — `llama-cpp/default` and `llama-cpp/prism` are one engine with two images — and a deploy picks one.

## What a spec says

```yaml
engine: vllm
variant: default
image: ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/vllm
version: 0.1.0
framework_version: "0.28.1"     # vLLM inside the image, not the image build
arch: [linux/arm64]
gpu_arch: ["12.1a"]             # GB10 is sm_121

runtime:
  serve: vllm serve
  model_arg: positional
  readiness: /v1/models         # how "ready" is decided
  metrics: /metrics             # where the engine metrics come from
  ports: {api: 8000, rendezvous: 29501}
  multi_node: {style: torchrun}
```

`framework_version` is checked at plan time and is not decoration: the rendered launch flags need a recent vLLM, and a tag can resolve to an older image than its name suggests.

A Mac runs no container, so a spec may also name a build for it: a gzipped tar the node downloads, checks against the hash and unpacks once.

```yaml
artifacts:
  darwin/arm64:
    url: https://example.org/engine-macos-arm64.tar.gz   # https only
    sha256: 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
    size: 17884868                                       # bytes, of the archive
    entry: engine/server                                 # the program inside it
```

A build that breaks one of these rules is left out with a line in the log, and the engine keeps its image. Runs on a Mac are not available yet, so nothing starts these builds today.

**Capabilities** say which topologies an engine claims: `solo` (one node), `cluster` (two — the size NVIDIA publishes guidance for), `mesh` (three or four, which needs either a QSFP switch or the switchless ring, and different NCCL settings from a pair). An engine that does not claim a size is not offered for it.

They can also say what the engine **serves**. A recipe's `serves:` is one of `chat`, `embedding`, `image`, `video`, `speech`, `transcription`, `music`, `decision`, and each renderer claims the kinds it knows how to launch — chat, and for vLLM embeddings and speech recognition too. A spec may claim for itself:

```yaml
runtime:
  serve: vllm serve
  model_arg: positional
  extra_args: [--omni, --log-stats]   # after the model, before the recipe's args
  param_flags: {port: --port, host: --host}
capabilities: {solo: true, serves: [image]}
```

The rule is the simplest one: a spec that lists `serves` claims **exactly** those kinds, in place of its renderer's, and a spec that lists nothing claims what its renderer does — which is every spec written before the field. So the engine above serves pictures and refuses a chat recipe, with the reason. A claim is a statement that the kind has been launched from this image, and the spec's `verified` is where that run is recorded; nothing is rendered because of it, so `serve` and `runtime.extra_args` have to be the whole launch. `extra_args` exists for a server that wants its model first: the fixed flags cannot ride in `serve`, which comes before the model, so the spec-driven renderer puts them after the model and the mapped params.

That renderer also starts the engine in the spec's `runtime.workdir` when it names one, as a `cd` line of the launch script. An image somebody else built keeps its files where its publisher put them, the engine runs as the operator rather than as root, and a server that writes beside itself is refused there; SGLang Diffusion's `outputs/` is why its spec says `workdir: /tmp`. The engines with a renderer of their own are launched where they always were. `GET /api/engines` reports `capabilities.serves` as what each engine serves, whoever made the claim: the spec's kinds when it lists any, the renderer's otherwise.

A server built of stages takes one more thing from the recipe. vLLM-Omni's speech and music deploys are two stages with a memory fraction each, and `engines.vllm-omni.stages` sets them one by one; it is rendered as `--stage-overrides`, and only an engine in `STAGE_ENGINES` (`spark_pulse/engines/base.py`, today vllm-omni alone) is handed it. ACE-Step is the one engine here whose API is not OpenAI's: a song is a job at the server's root, and its readiness answers as soon as the server listens, before the models are loaded by the first song. Two engines serve `decision`, a System 1 model that answers typed questions about a state with probabilities: `sglang/clef`, a second variant of SGLang on the stock 1.0 image whose spec narrows what it serves to decisions (a Clef checkpoint answers `POST /v1/systemone` with no extra flag), and `laya`, Laya's own server built on NGC PyTorch, which lists no models, publishes no metrics and applies its authors' calibration temperatures itself. A recipe picks the variant by its `engine: sglang/clef`. The deploying guide says how each kind is asked for and measured.

## Spanning nodes

`multi_node.style` says *how* an engine crosses machines, and each style is a different shape:

| Style | Engine | What each rank runs |
| --- | --- | --- |
| `torchrun` | vLLM | Every rank `vllm serve` with `--nnodes/--node-rank/--master-addr/--master-port`; ranks above zero add `--headless`. |
| `sglang` | SGLang | Every rank the launch server with `--nnodes/--node-rank/--dist-init-addr`. |
| `llama-rpc` | llama.cpp | Workers run `ggml-rpc-server -H 0.0.0.0 -p <ports.rpc>`; rank zero runs `llama-server` and is handed `--rpc host:port,…` naming every worker. |
| `none` | the rest | One node. A second is refused at plan time, with why. |

The RPC style is the one without a rendezvous. Rank zero is the only rank that loads the model, and it connects out to the workers *when it loads it* — so workers are launched first and rank zero last, which is the order every deployment already uses. A worker serves no HTTP and answers no readiness endpoint: readiness is rank zero's, and the other ranks are watched for having exited. The pre-flight checks `ports.rpc` on the workers, which are the machines that bind it.

**Ordering alone is not enough, so rank zero waits for the port.** Measured on a two-node run: worker and head started in the same second, the head dialled `--rpc …:50052` at 0.27s, every endpoint refused — and llama.cpp carried on, because an RPC device it cannot reach is a device that is not there. The model loaded onto the head's own GPU and served from one machine while the run said two, with nothing failing anywhere. So before rank zero is launched, the control plane connects to each worker's RPC port at the node's **registered** address (up to 90s, asked every second). A worker that never listens fails the deploy and is named; a worker whose container has already exited fails at once, with its logs.

**The `--rpc` list is the one launch address that is not the registered one.** Every other engine names a rank where the control plane reaches it, which for a rendezvous is right — a few bytes at startup. RPC is not that: it carries every activation tensor of every token, and a Spark's registered address is usually the management NIC. So each endpoint takes the worker's fabric address when a *verified* fabric apply recorded one that shares a `/24` with the head's — the cable between those two machines, per [the fabric scheme](nodes.md#fabric) — and the registered address otherwise. Nothing is probed to decide it and nothing is guessed: the registry's record of an apply this control plane ran is the evidence, the same evidence model replication uses. A run that fell back says so in the deploy plan's warnings, per worker, with the reason and what to run.

A variant opts in by declaring both halves — `capabilities.cluster: true` and `multi_node: {style: llama-rpc}`. `llama-cpp/default` declares neither and stays solo; `llama-cpp/prism` (PrismML's fork, for their ternary GGUFs) declares both. Claiming the size without naming a style is refused, and the refusal says what to declare.

**The control plane decides where the model bytes come from, not the engine.** `-hf` makes `llama-server` resolve the repository itself and download the GGUF into `LLAMA_CACHE` — which on a real run meant the model was downloaded twice: once to `~/.cache/huggingface` because the control plane refuses a deploy whose model is not in the catalogue, then again by the engine, with the copy [replication](models.md) had already put on the peer ignored. So for any engine declaring `model_arg: -hf`, the plan asks the node that will load the model — the head, through its own agent; the RPC workers load nothing — whether it holds the file, and renders `-m /home/spark/.cache/huggingface/hub/models--…/snapshots/<rev>/<file>` when it does. The recipe's `--hf-file` is the selector and stays the only place a packing is named; it is dropped from the rendered arguments once `-m` is used, because left in it sends `llama-server` back to the hub for the file it was just handed. Nothing here is a refusal: a node that does not hold the file, a repository holding several `.gguf` with no `--hf-file` to choose between them, or a node that cannot be asked all keep `-hf` exactly as before, with a plan warning saying the engine will fetch its own copy. The plan reports which happened as `model_source` (`hf-cache` or `engine-download`) and the resolved path, and the deploy preview shows both — so presence and replication mean the same thing for llama.cpp as for every other engine.

## Where images come from

```mermaid
flowchart LR
  IDX["Engine index<br/>ghcr.io/…/spark-pulse-engine/index:latest"] --> REG["Engine registry<br/>in the control plane"]
  CACHE["Last fetched copy<br/>~/.cache/spark-pulse/engines"] --> REG
  REG --> UI["Engines page"]
  REG --> PLAN["Plan / deploy"]
```

An index is an OCI artifact listing published engine images, their digests and each engine's full spec. Nothing about an engine ships with Spark Pulse: the registry is the configured indexes, fetched in the background when a cache is missing or older than `engine_index_cache_ttl_seconds`, and served from the last fetched copy otherwise — so a restart without network keeps every engine it had. A fresh install has no engines until that first fetch lands (seconds, with network). Each engine is marked `available` or not — one whose image has not been published is listed but not offered.

The **Engines** page of Library (`/engines`) shows per engine: the image, whether this node has it, its size, its digest, and **digest drift** — the same tag now resolving to a different image than the one on disk. Expanding a row asks every node whether it holds that image; a node that cannot be asked is *unknown*, never *absent*, because "we could not ask" is not a reason to pull 26 GB again.

The switch beside an engine's badge enables or disables it, next to the image it gates — the last enabled engine cannot be switched off, because nothing would be deployable. Copying an image to other machines names them first: *copy to every registered node* was one click and, on a four-node cluster, 26 GB a machine.

Which indexes are consulted, the cache lifetime and the default engine are the page's **Sources** section (`/engines#sources`), beside the catalogue they fill, and save on their own. Each configured index shows how many engines it published and when, or why its last fetch failed; **Use the default index** puts back the one Spark Pulse ships with; and the default engine is picked from the engines the indexes publish. When `SPARK_PULSE_ENGINE_INDEXES` is set, the environment decides and the field is read-only.

## Distributing images across nodes

The control node runs a registry (`image_registry` in the config) and every other node pulls from it:

- **`local`** (default) — a full registry, seeded deliberately with the images you chose. A cache's blob expiry has a long-standing sharp edge, and a fixed cluster wants determinism.
- **`proxy`** — a pull-through cache holding the upstream credential.

Either way, registry credentials stay on the control node: workers pull anonymously from it.

## Adding your own

Point `engine_indexes` at your own index artifact, or at an `index.yaml` on disk. An engine this build has no renderer for by name is rendered from its spec alone, as one process on one node; a fork that speaks an existing dialect says `runtime.renderer: vllm` (or `sglang`, `llama-cpp`) and spans nodes the way that engine does. A spec can also say `build: {external: true}` with a `tag`, which means *use this image, do not try to build it* — that is how `trtllm`, `modular-max` and `atlas` are wired to images published by other people.
