# Engines and the registry

## A plugin, not a template

An engine plugin decides four things a recipe cannot: how to render the launch command, which ports the engine wants, how readiness is decided, and where its metrics live. `ENGINE_CLASSES` maps a name to a plugin; `EngineSpec` is the data half, a pydantic model with `extra="allow"` so an index can carry fields this build has not heard of without failing to load.

An engine the index adds does not need a release of the control plane. `registry.engine_class(spec)` asks, in order: the renderer the spec names (`runtime.renderer` — any engine class, or `solo`, for a fork that speaks an existing dialect), the class registered for its engine name, the class its `multi_node.style` implies, and otherwise `GenericEngine` — the spec-driven solo renderer, which builds the launch from `serve`, `model_arg`, `param_flags` and `extra_args` alone and refuses more than one node at plan time. Such an engine has no class to say what it serves, so its spec may: `capabilities.serves` lists the kinds it claims, replacing the renderer's own set (chat) rather than adding to it, and absent it changes nothing. It also starts the launch in the spec's `runtime.workdir` when one is named — a `cd` line of the script, never part of the command, so the liveness probe still looks for the program — which no renderer with a class of its own does. Only a renderer the spec *names* and this build lacks is refused, by name. A recipe pins a variant with the same form the registry takes, `engine: sglang/inkling-2-mini`; the parser splits it into the engine its `engines:` block is keyed by and the variant a deploy then selects unless the request names another.

Nothing about an engine ships in the wheel. The registry is the configured `engine_indexes`, served from their disk cache and topped up in the background when one is missing or stale; a fresh install has no engines until the first fetch lands, and a lookup says so. Simulation reads a fixed index from `spark_pulse/mock/engines/`.

```mermaid
flowchart TD
  D["Last fetched copy<br/>~/.cache/spark-pulse/engines"] --> M["merge"]
  I["Engine index (OCI artifact)<br/>images + digests + availability"] --> M
  M --> REG["EngineRegistry<br/>cached, TTL"]
  REG --> AV{"available?"}
  AV -->|"image published"| OFF["Offered on the deploy form"]
  AV -->|"no image yet"| LST["Listed, not offered"]
```

## How an engine spans nodes

Each engine speaks its own dialect, and the class renders it:

| Engine | Across nodes |
|---|---|
| vLLM | `--nnodes`, `--node-rank`, `--master-addr`, `--master-port`. |
| SGLang | `--dist-init-addr`. |
| llama.cpp | Only a variant declaring `multi_node: {style: llama-rpc}`: every rank above zero runs `ggml-rpc-server`, rank zero loads the model and is handed `--rpc` for all of them, preferring each worker's fabric address. Rank zero starts last, and only once every worker's port answers. |
| TensorFold | Only with `multi_node: {style: tensorfold}`: every rank runs the same serve line with `--tp`, `--rank` and `--master` on the head's fabric address. |
| Anything else | One node. |

## Resolving what will run

At plan time the registry turns *engine + variant* into an exact image reference, and checks the engine's own framework version — the vLLM inside the image, as opposed to the image build. The rendered flags need a recent vLLM, and a tag can resolve to an older image than its name suggests, so the check happens before anything is started rather than in a container log four minutes later.

A recipe written in the v1 format names a `container:` such as `vllm-node`; the registry claims those through `legacy_tags`, so an old recipe resolves to an exact spec instead of a name nobody owns.

## Digest drift

The same tag can resolve to a different image than the one on disk. The Engines page shows that as *newer digest published*, with both digests, rather than silently running last month's build because the tag matched.

## The image registry

Every node pulls its engine images from one registry, by default on the control node (`image_registry.host`: `control`, `off`, or a node id that runs it through its agent):

- **`local`** — a full registry seeded deliberately with `skopeo copy --all --preserve-digests`. The default, because a pull-through cache's blob expiry has a long-standing sharp edge and a fixed cluster wants determinism.
- **`proxy`** — a pull-through cache holding the upstream credential.

The registry speaks plain HTTP, which Docker trusts only on loopback, so a node pulls `127.0.0.1:5000/<repo>@<digest>` and its agent opens that port for the length of the pull as a relay to the registry. Nothing writes `insecure-registries`. With `off` — the default without a control agent or in HA — every node pulls from upstream.

Workers pull anonymously. Registry credentials never leave the registry's host, which is the same rule the Hugging Face token follows.

## Pre-flight and images

An image that is not on a node yet is a **delay**, not a failure. An image with no build for a node's platform is a failure, refused at plan time before the pull, and a pull that fails for that reason is never retried. The pre-flight reports how many bytes have to move and to which node, so "the first four minutes are a pull" is something you are told rather than something you infer from silence.
