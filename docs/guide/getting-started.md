# Getting started

## What you need

- A machine to run models on:

  | Machine | Engines published for it |
  |---|---|
  | DGX Spark and other GB10 machines (`linux/arm64`) | every engine in the index but the two for Macs |
  | Linux PC or workstation with an NVIDIA GPU, Blackwell cards included (`linux/amd64`) | vLLM, SGLang, llama.cpp (their `default` builds) |
  | Apple silicon Mac (`darwin/arm64`), [joined as a node](joining.md) | llama.cpp, MLX, and Apple's own model on macOS 27 |

  A recipe written for a Spark's 128 GB of shared memory may not fit a card with less of its own.
- Python 3.10 or newer. The dev scripts default to 3.14.
- On Linux: Docker or Podman with the NVIDIA Container Toolkit, reachable by the user Spark Pulse runs as (not Podman 6.2.0, which cannot start a GPU engine when rootless; 6.2.1 can). A Mac needs neither.

For trying it out, none of that: simulation mode runs the whole app against a simulated Spark with no Docker and no GPU.

## Install

```bash
python3 -m venv ~/spark-pulse
source ~/spark-pulse/bin/activate
pip install spark-pulse
```

That installs the `spark-pulse` command. It lives in a virtual environment because DGX OS refuses a plain `pip install` into the system's Python. A new terminal needs the `activate` line again; the service below does not.

## Run it

```bash
spark-pulse start
```

The UI is on `http://localhost:8100` unless you changed `webui_port`. Swagger for the API is at `/docs`.

To run it as a service instead:

```bash
spark-pulse install          # systemd unit, system-wide
spark-pulse install --user   # or a user unit
spark-pulse status
```

## The agent

Every machine Spark Pulse acts on runs an agent — **including the machine the control plane itself is on**, unless you run the control plane [on its own](topologies.md), in which case every GPU node runs one and [joins](joining.md). `service_for()` has no local branch, so a node with no agent cannot be acted on at all.

```mermaid
sequenceDiagram
  participant O as Operator
  participant CP as Control plane
  participant N as Node
  O->>CP: add node (address, SSH user), or mint a join token
  CP->>N: install the agent binary (SSH, once), or the node runs the join command
  N->>CP: enrol with a single-use token
  CP-->>N: certificate + trust bundle
  N->>CP: dial back, hold the session open
  Note over CP,N: SSH is never used again
```

SSH does at most one job: carrying the agent onto the machine during bootstrap. A node that [joins](joining.md) with a token needs no SSH at all. After that the agent dials the control plane and holds a mutually-authenticated gRPC stream open, so the control plane listens on one inbound port rather than one per node.

## Try it without hardware

Simulation mode gives you the whole UI over a simulated two-node cluster: a GB10 that reports `[N/A]` for GPU memory exactly as the real one does, a Docker daemon in memory, and a model catalogue. `SPARK_PULSE_SIM_PROFILE=spark-with-helper` adds the privileged helper to every node, and `SPARK_PULSE_SIM_FLEET=control-only` gives a control node that takes no runs and two peers.

```bash
git clone https://github.com/kharkevich-engineering-lab/spark-pulse
cd spark-pulse
python3 -m pip install -e ".[dev]"
cd web && npm install && npm run build && cd ..
./scripts/run-backend.sh          # http://localhost:8100
```

Everything in [the tour](tour.md) was captured from exactly that.

## Deploy something

1. Open **Recipes** and pick a recipe, or press ⌘K (Ctrl K) and type its name.
2. Press **Deploy**. **Deploy options** sets the nodes, the port and the GPU memory; **Preview** shows the resolved engine, image, model and the command that will run, plus a pre-flight verdict per node.
3. Accept. The run appears on **Runs**, under Live. Its page has its ranks, its engine metrics, its log and its events.

If the model is not downloaded, the deploy is not refused: it offers to download it and starts the deployment when the download finishes.

Next: [deploying a model](deploying.md), or [the tour](tour.md).
