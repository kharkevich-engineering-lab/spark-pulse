---
title: What Spark Pulse is
description: A control plane that runs inference engines on your own machines, from a browser, the CLI, the HTTP API or MCP.
---

Spark Pulse runs inference engines on machines you own: NVIDIA DGX Spark first, then x86-64 Linux PCs with an NVIDIA GPU, and Apple silicon Macs. It starts vLLM, SGLang, llama.cpp and the other engines in the engine index on one machine or on several. You drive it from a browser, the `spark-pulse` command, the HTTP API or MCP.

It reads the formats of [spark-vllm-docker](https://github.com/eugr/spark-vllm-docker): its recipes, mods, engine images and fabric addressing work here unchanged. How a cluster is run is Spark Pulse's own. [Compatibility](upstream-cluster-parity.md) lists what is shared and what is not.

![A run's page](assets/screenshots/jobs.png)

:::note
Not affiliated with NVIDIA. NVIDIA, DGX and related marks belong to their owners. Spark Pulse is MIT-licensed, © Kharkevich Engineering Lab.
:::

## What you can do

| | |
|---|---|
| **Run a model** | Pick a [recipe](guide/recipes.md): a model, an engine and its arguments in one file. A pre-flight check says whether the run is ready, slow or blocked before anything starts. [Deploying](guide/deploying.md) |
| **Try it** | Chat with the run, embed text, draw a picture or transcribe a recording, and check that the model answers. [Playground](guide/playground.md) |
| **Ask for it** | One of your own running models answers about this installation and does what you ask, asking first before a change that matters. [The assistant](guide/assistant.md) |
| **Measure it** | Speed, first-word time, scaling with users, and what the node did meanwhile, compared across runs. [Benchmarks](guide/benchmarks.md) |
| **Keep the models** | Download from Hugging Face, see which node holds a verified copy, copy to other nodes, delete. [Models](guide/models.md) |
| **Choose engines** | See which engine images each node holds, pull and remove them. [Engines](guide/engines.md) |
| **Watch the machines** | Memory, GPU, pressure, the fabric and the events each node reports. [Monitoring](guide/monitoring.md) |

## How it is built

A **control plane** (Python, with a web UI) decides. A **node agent**, one static binary per node, executes: containers, GPU readings, model files, the network fabric. Agents dial the control plane over gRPC with mutual TLS. An optional **helper** on each node does the few things that need root. A node works without it, and what needs it says so.

```mermaid
flowchart LR
  UI["Browser · CLI · MCP"] --> CP["Control plane"]
  A1["Agent, spark-01"] -->|"gRPC, mTLS"| CP
  A2["Agent, spark-02"] -->|"gRPC, mTLS"| CP
  A1 --- H1["Helper (optional)"]
  A2 --- H2["Helper (optional)"]
```

The control plane reaches its own machine through that machine's agent, like any other node. One run on one box and a run across four nodes take the same path.

You can run Spark Pulse three ways: on a single box (the default), as a control plane with agent-only nodes, or as several control planes on one PostgreSQL database. [Topologies](guide/topologies.md) compares them.

## Where to start

- [Getting started](guide/getting-started.md): install it and get a first answer from a model. Simulation mode needs no GPU.
- [A tour of the UI](guide/tour.md): every page in a few lines.
- [Joining a node](guide/joining.md): add a second Spark, a PC or a Mac.

Multi-node runs have been measured on two DGX Sparks with vLLM, SGLang and llama.cpp. Three and four nodes, a discrete Blackwell card and several Macs together have not been measured.
