# Spark Pulse

[![PyPI](https://img.shields.io/pypi/v/spark-pulse)](https://pypi.org/project/spark-pulse/)
[![Python](https://img.shields.io/pypi/pyversions/spark-pulse)](https://pypi.org/project/spark-pulse/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Docs](https://img.shields.io/badge/docs-site-informational)](https://kharkevich-engineering-lab.github.io/spark-pulse/)

**A control plane for running LLM inference on NVIDIA DGX Spark: one machine or a cluster.**

Pick a recipe, press deploy, and Spark Pulse puts the engine on the nodes you chose. It checks the memory, the ports, the image and the model before anything starts, moves the bytes over the fastest link, and watches the run until you stop it. It works from a browser, from the command line, and from any MCP client.

Recipes, mods and engine images are format-compatible with [spark-vllm-docker](https://github.com/eugr/spark-vllm-docker), so what you already have keeps working. Running the cluster is Spark Pulse's own job: an agent on every node, with no SSH after the first install.

![A node's page: memory, GPU clocks and power, pressure, events, processes, the helper and the doctor](https://raw.githubusercontent.com/kharkevich-engineering-lab/spark-pulse/main/docs/assets/screenshots/fleet-monitoring.png)

## What it does

- **Deploys models.**
  - Engines: vLLM, SGLang, llama.cpp, TensorRT-LLM, vllm-omni and others, all from an engine index. A new engine is an index entry, not a release.
  - Runs span nodes in each engine's own way: tensor parallel for vLLM, `--dist-init-addr` for SGLang, the RPC backend for llama.cpp.
  - Serves chat, embeddings, transcription, image, video, speech and music.
- **Checks before it starts.** A pre-flight on every node answers *ready*, *slow* (bytes must move first) or *blocked*, and says why. It knows a run's memory claim beside the runs already on a node, so a second model is refused before the download, not after the pull.
- **Moves models and images itself.**
  - Downloads go straight to the node that needs them.
  - Nodes pull from each other over mTLS with 8 parallel streams, on the ConnectX fabric when there is one. A 31 GB model takes about a minute between two Sparks.
  - Images come from a registry on the control node.
- **Monitors every node through its agent.**
  - GPU readings come from NVML: clocks, power, energy, throttle reasons, ECC and Xid errors.
  - Memory readings: pressure, reclaim stalls, and contiguous free memory.
  - Each run's own engine metrics, and which run holds each GPU process.
- **Diagnoses and repairs.** The doctor runs a catalogue of checks: the agent, Docker, the GPU stack, the fabric, kernels and drivers, disk and clock. It repairs what it can through a small root helper with a closed set of actions. What it can't repair, it prints as the line to run.
- **Grows from one box to a cluster.**
  - The default is one Spark that is both control plane and node.
  - Add peers from the browser, or with a one-line join command and no SSH.
  - Run the control plane on its own machine, or several of them behind a load balancer with a leader lease.
  - Configures the ConnectX fabric and reads it back.
- **Is automatable.** Everything in the UI is a REST call, and nearly every call is an MCP tool. The MCP endpoint supports every MCP revision from 2024-11-05 to 2026-07-28 and signs MCP clients in with OAuth when auth is on.

## Quick start

Try it with no hardware. Simulation mode runs the whole app against a simulated cluster:

```bash
python3 -m pip install spark-pulse
SIMULATION_MODE=1 spark-pulse start
```

Open `http://localhost:8100`.

On a DGX Spark, install it and run it as a service:

```bash
python3 -m pip install spark-pulse
spark-pulse install        # a systemd unit; add --user for a user unit
spark-pulse status
```

The first start installs an agent for this machine, so the Spark is its own first node. To add another, open **Nodes → Join a node**, or mint a token:

```bash
spark-pulse node join-token --name spark-b
```

That prints the command to run on the new node, which then waits for you to admit it. [Getting started](https://kharkevich-engineering-lab.github.io/spark-pulse/#/guide/getting-started) has the details. [Topologies](https://kharkevich-engineering-lab.github.io/spark-pulse/#/guide/topologies) covers a control plane with no GPU (`spark-pulse start --control-only`) and HA.

## How it fits together

```mermaid
flowchart LR
  UI[Browser] --> CP
  MCP[MCP client] --> CP
  CLI[CLI / REST] --> CP
  CP[Control plane<br/>FastAPI + React] -- mTLS stream --> A1[Agent<br/>spark-a]
  CP -- mTLS stream --> A2[Agent<br/>spark-b]
  A1 --- H1[Helper<br/>root, closed actions]
  A2 --- H2[Helper]
  A1 -- Docker --> E1[Engine rank 0]
  A2 -- Docker --> E2[Engine rank 1]
  A1 <-. models over the fabric .-> A2
```

- **The control plane coordinates; agents execute.** Every container, image, GPU reading and model file is reached through the node's own Rust agent. That includes the machine the control plane runs on, which it reaches over loopback exactly as it reaches a peer. A test fails if any control-plane module shells out or touches a node directly.
- **The agent** is one static binary per architecture (aarch64 and x86_64). It installs itself and updates itself over its stream.
- **The helper** is an optional root service with a fixed list of actions, used for things like dropping caches, configuring the fabric and repairing ownership. It replaces sudo rules.
- **State** lives in SQLite by default, or PostgreSQL for HA. Schema upgrades are versioned, and only the leader migrates.

[Architecture](https://kharkevich-engineering-lab.github.io/spark-pulse/#/architecture/overview) has the full picture.

## Screenshots

| Runs | Recipes |
|---|---|
| ![A run's page](https://raw.githubusercontent.com/kharkevich-engineering-lab/spark-pulse/main/docs/assets/screenshots/jobs.png) | ![Recipes](https://raw.githubusercontent.com/kharkevich-engineering-lab/spark-pulse/main/docs/assets/screenshots/recipes.png) |
| **Nodes** | **Engines** |
| ![Nodes](https://raw.githubusercontent.com/kharkevich-engineering-lab/spark-pulse/main/docs/assets/screenshots/fleet.png) | ![Engines](https://raw.githubusercontent.com/kharkevich-engineering-lab/spark-pulse/main/docs/assets/screenshots/library-engines.png) |

Every screenshot comes from simulation mode. [A tour of the UI](https://kharkevich-engineering-lab.github.io/spark-pulse/#/guide/tour) walks through each page.

## Tested on hardware

On two DGX Sparks over the ConnectX fabric:
- vLLM tensor parallel and llama.cpp over RPC, both benchmarked;
- peer model pulls;
- NVML parity with `nvidia-smi`;
- helper installs and updates.

Three or more nodes and SGLang across machines have not been measured yet. [Upstream cluster parity](https://kharkevich-engineering-lab.github.io/spark-pulse/#/upstream-cluster-parity) lists what is open.

**On the way:** Apple Silicon Macs as nodes, running engines natively on Metal ([#515](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/515)).

## Configuration

Settings layer in this order, each overriding the one before:
1. the bundled `config.yaml`;
2. `~/.config/spark-pulse/settings.json`, written by the Settings page;
3. environment variables.

Secrets live in `~/.config/spark-pulse/secrets.json` (mode 0600).

| Common keys | Default | |
|---|---|---|
| `webui_port` / `WEBUI_PORT` | `8100` | The UI and API port. |
| `database_url` / `SPARK_PULSE_DATABASE_URL` | SQLite | Any SQLAlchemy URL. PostgreSQL for HA. |
| `auth_enabled` / `SPARK_PULSE_AUTH_ENABLED` | `false` | OIDC sign-in for the UI, and OAuth for MCP. |
| `mcp_enabled` / `SPARK_PULSE_MCP_ENABLED` | `true` | The `/mcp` endpoint. |
| `cors_allowed_origins` | `[]` | Browser origins allowed to call the API. Never `*`. |

With auth off, the API trusts the browser it is talking to. CORS takes an explicit origin list, and state-changing requests from a foreign origin are refused. The [configuration reference](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/configuration) has every key. The [CLI](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/cli), [HTTP API](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/api) and [MCP](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/mcp) references cover the rest.

## Development

```bash
python3 -m pip install -e ".[dev]"
cd web && npm install && cd ..
./scripts/run-dev-server.sh     # backend :8100 in simulation, Vite :3000
pytest                          # backend
cd web && npm run test:run      # frontend
```

[Development](https://kharkevich-engineering-lab.github.io/spark-pulse/#/development) covers the agent and helper builds, the e2e suite, a mock OIDC provider and the release. Pull requests use conventional-commit titles.

## License

[MIT](LICENSE). Copyright © Kharkevich Engineering Lab.

> Not sponsored by, endorsed by or affiliated with NVIDIA Corporation. NVIDIA, DGX and related marks belong to their owners.
