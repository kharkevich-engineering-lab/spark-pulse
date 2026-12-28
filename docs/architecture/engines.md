---
title: Engines and the registry
description: How the engine layer works. Where specs come from, which renderer runs one, how an engine spans nodes, how the image is chosen and pulled, and how the image registry serves the nodes.
---

An engine is a spec plus a renderer. The spec is data: an image, ports, readiness, flags. The renderer is code that turns a spec and a recipe into one launch script per rank. This page covers how the two meet. Every field of a spec is in [Engine spec format](../reference/engine-spec.md). What an operator sees is in [Engines and images](../guide/engines.md).

## Where specs come from

Nothing about an engine ships with Spark Pulse. The registry is the set of indexes named in `engine_indexes`. Each index is an OCI artifact holding an `index.yaml` of specs, so adding an engine or a variant is a change to an index and needs no release.

```mermaid
flowchart TD
  I["Engine indexes<br/>OCI artifacts"] --> F["Fetch<br/>background"]
  F --> C["Disk cache<br/>~/.cache/spark-pulse/engines"]
  C --> REG["EngineRegistry"]
  REG --> AV{"available?"}
  AV -->|"image published"| OFF["Offered on<br/>the deploy form"]
  AV -->|"no image yet"| LST["Listed,<br/>not offered"]
```

- The cache is what a restart serves, with or without a network. A fetch never blocks startup.
- A cache older than `engine_index_cache_ttl_seconds` (default one hour) is refreshed in the background. A failed fetch is tried again after a minute at the earliest, and the last error shows on the Engines page.
- With several indexes, a later one replaces an earlier entry with the same `engine/variant`.
- A fresh install has no engines until the first fetch lands. A lookup says that, not "unknown engine".
- Simulation reads the fixed set in `spark_pulse/mock/engines/` and never fetches.

An engine is usable when its spec says it is `available` and the engine is enabled in settings. An image that was never published is listed but not offered, because pulling it only returns a 403.

## Which renderer runs a spec

`registry.engine_class(spec)` takes the first answer of four:

1. The renderer the spec names in `runtime.renderer`. It may be any engine class or `solo`. This is how a fork of vLLM runs as `vllm` without a new class.
2. The class registered for the engine's name: `vllm`, `sglang`, `llama-cpp`, `trtllm`, `modular-max`, `atlas`, `tensorfold`.
3. The class that `runtime.multi_node.style` implies: `llama-rpc` or `tensorfold`.
4. `GenericEngine`, which builds the launch from the spec alone: `serve`, `model_arg`, `param_flags` and `extra_args`. It refuses more than one node at plan time, because it has no rendezvous to render.

A name that does not match is never an error, except one the spec asked for by `runtime.renderer` and this build lacks. That is refused by name, because rendering it as something else would launch a command nobody wrote.

Two other things come from the spec and not the class:

- **What it serves.** A renderer serves `chat` unless the spec lists `capabilities.serves`. The list replaces the renderer's set. A recipe's `serves` is checked against it at plan time.
- **Where it starts.** `GenericEngine` honors `runtime.workdir` with a `cd` line in the launch script, kept apart from the command so the liveness probe still finds the program. The engines with a class of their own start where they always did.

A recipe can pin a variant in the same form the registry takes, `engine: sglang/inkling-2-mini`. A request that names the same bare engine and no variant keeps the recipe's pick. A request that names another one wins. Without either, the configured `default_engine` is used.

## How an engine spans nodes

The renderer decides the dialect, and the spec's `capabilities` say how many nodes it claims. Sizes above four are refused for every engine.

| Engine | Across nodes |
|---|---|
| vLLM | `--nnodes`, `--node-rank`, `--master-addr` and `--master-port`. |
| SGLang | `--nnodes`, `--node-rank` and `--dist-init-addr`. It sends them at one node too. |
| llama.cpp | Only a variant with `multi_node.style: llama-rpc`. Every rank above zero runs `ggml-rpc-server`. Rank zero loads the model and gets `--rpc` naming each worker, by its fabric address when a fabric apply verified one. Rank zero starts last. |
| TensorFold | Only a variant with `multi_node.style: tensorfold`. Every rank runs the same serve line with `--tp`, `--rank` and `--master`, the last one the head's fabric address. |
| TensorRT-LLM, Modular MAX, Atlas, and any engine with no renderer | One node. |

A worker in the llama.cpp style serves no HTTP, so the run waits for each worker's RPC port before it starts rank zero.

## Resolving what will run

At plan time the registry turns an engine and variant into one exact image reference: `image@digest` when the spec has a digest, otherwise `image:tag`. Two checks follow before anything starts.

- **Framework version.** The vLLM renderer needs vLLM 0.11.1 or newer, and a tag can point at an older image than its name suggests. The plan compares the spec's `framework_version` with that floor and refuses an image that is too old. A spec with no `framework_version` passes with a warning, because it cannot be checked.
- **Platform.** An image with no build for the node's platform is refused here, and so is an engine that is only a Mac download when no Mac is named.

A version 1 recipe names a `container:` tag such as `vllm-node`. The registry finds the spec that lists the tag in `legacy_tags`, so an old recipe gets an exact image and digest, not the engine's default variant. A tag nobody claims falls back to the default image with a warning. A tag that belongs to another engine than the one selected does too. A request that names an engine always wins over the tag.

## Digest drift

A tag can move. The Engines page compares the digest of the local copy of an image with the one the index publishes for it, and says *newer digest published* when they differ. Nothing pulls on its own. A spec with a `digest` always pulls that exact image.

## The image registry

Nodes pull engine images from one registry. `image_registry.host` says where it runs:

| Host | Meaning |
|---|---|
| `control` | On the control node. The default when the control plane has an agent of its own. |
| a node id | On that node, through its agent. |
| `off` | None. Every node pulls from upstream. The default for a control-only plane and in HA, where `control` would name a machine that moves. |

`image_registry.mode` picks what the registry is:

- **`local`**, the default: a full registry seeded on purpose with `skopeo copy --all --preserve-digests`, so every hop is byte-identical. A fixed cluster wants that determinism.
- **`proxy`**: a pull-through cache that holds the upstream credential.

The registry speaks plain HTTP, which Docker trusts only on loopback. A node therefore pulls `127.0.0.1:5000/<repo>@<digest>`, and its agent opens that port for the length of the pull as a relay to the registry. Nothing writes `insecure-registries`. Workers pull anonymously, and the registry's credentials never leave its host, the rule the Hugging Face token follows too.

## Pre-flight and images

A missing image is a delay, not a failure. The pre-flight reports how many bytes have to move and to which node, so that a slow first start is something you are told. A pull that fails is retried up to three times, except when the cause is a missing build for the node's platform. No retry changes that, so it fails at once.

## What the planner adds

The planner builds each rank's container from the spec and the node's facts:

- It sets `HF_HOME` to the model cache it binds, and `HF_HUB_DISABLE_SHARED_BLOBS=1`.
- A device from the spec's profile is passed only where the node has it. `/dev/infiniband` is dropped on a node with no ConnectX adapter, and says so, while a run of more than one rank is not started without it. A device the operator listed in settings is passed as given.
- On a rootless runtime the `nofile` limit is lowered to the node's reported hard limit, with a warning, because the runtime would otherwise refuse to start the container.
- A run that does not fit in memory beside the runs already on the node is refused by the plan, the pre-flight and the deploy with the same numbers. `skip_memory_fit`, or **Deploy anyway** in the app, starts it regardless.

Rootless Podman 6.2.0 is refused by the pre-flight, because it cannot start a GPU engine, and 6.2.1 and later work.

## Engines on a Mac

A Mac runs no container. A spec can carry `artifacts` for `darwin/arm64`: a gzipped tar the node's agent downloads, checks against the `sha256` in the index and unpacks, or a system engine the agent already knows. See [Engine spec format](../reference/engine-spec.md#artifacts) and [Macs](../guide/macs.md).
