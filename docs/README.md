# Spark Pulse

A control plane for running inference engines on your own machines: NVIDIA DGX Spark first, x86-64 Linux PCs with an NVIDIA GPU, and Apple silicon Macs. It runs vLLM, SGLang, llama.cpp, TensorRT-LLM and the rest of the engine index, on one machine or across several, from a browser, the CLI, the HTTP API or MCP. [Which engine runs where](guide/getting-started.md#what-you-need).

It reads the formats of [spark-vllm-docker](https://github.com/eugr/spark-vllm-docker): its recipes, mods, engine images and fabric addressing work here unchanged. How the cluster is run is its own ([what is shared and what is not](upstream-cluster-parity.md)).

![A run's page](assets/screenshots/jobs.png)

> **Not affiliated with NVIDIA.** NVIDIA, DGX and related marks belong to their owners. Spark Pulse is MIT-licensed, © Kharkevich Engineering Lab.

## The shape of it

Three pieces. The **control plane** (Python, FastAPI and a React UI) decides. A **node agent** (one static Rust binary per node) executes: Docker, GPU readings, model files, the fabric. It dials the control plane over gRPC with mutual TLS. The optional **helper**, a second binary beside the agent, does what a static, unprivileged binary cannot: NVML readings, and as root services eBPF probes, kernel knobs and repairs. A node runs without the helper; what needs it says so.

```mermaid
flowchart LR
  UI["Browser · CLI · MCP"] --> CP["Control plane"]
  A1["Agent, spark-a"] -->|"gRPC, mTLS"| CP
  A2["Agent, spark-b"] -->|"gRPC, mTLS"| CP
  A1 --- H1["Helper (optional)"]
  A2 --- H2["Helper (optional)"]
  A1 --> D1[("Docker · GPU · disk")]
  A2 --> D2[("Docker · GPU · disk")]
```

The control plane never touches a node directly, including the machine it runs on: its own agent is reached over loopback like any other. So one rank on one box and one rank of a four-node run are the same code path.

## What it does

| | |
|---|---|
| **Recipes** | A model, an engine and its arguments in one file. Bundled, your own, or installed from an OCI collection. Each says whether it fits this fleet. |
| **Deploy** | One form for one node or four. A pre-flight checks images, ports, memory and the fabric first, and answers *ready*, *slow* or *blocked*. |
| **Runs** | Per-rank state, the engine's own metrics, logs, the event history and benchmarks. Chat, embeddings, image, video, speech, transcription, music and decision models. |
| **Nodes** | GPU, memory, pressure and disk per node, the processes on each GPU, the ConnectX fabric, and the doctor, which diagnoses a node and repairs what it can. |
| **Models** | Download from Hugging Face, see each node's copy as verified, partial or absent, replicate over the fabric, delete. |
| **Engines** | The engine index, which nodes hold each image, pull and remove. A new engine is an index change, not a release. |

## Topologies

- **A single box.** One process, SQLite, and its own agent. The default.
- **A control plane plus agent-only nodes.** The control plane on a machine with no GPU, every Spark joining with a token.
- **HA.** Several control planes on PostgreSQL; one leads, the others stand by.

[Topologies](guide/topologies.md) compares them.

## Start here

- [Getting started](guide/getting-started.md): install, run, deploy something. Simulation mode needs no Spark.
- [Joining a node](guide/joining.md): add a second Spark.
- [A tour of the UI](guide/tour.md): every page.
- [Architecture](architecture/overview.md): how the pieces fit.

Multi-node has run on two DGX Sparks with vLLM, SGLang and llama.cpp. Three and four nodes and the fabric's full bandwidth have not been measured; [the compatibility page](upstream-cluster-parity.md) lists what is still open.
