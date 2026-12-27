---
title: Getting started
description: Install Spark Pulse and get a first answer from a model, on a DGX Spark, a Linux PC with an NVIDIA GPU, or with no GPU at all.
---

By the end of this page a model is running and has answered you. Start with [simulation](#try-it-with-no-gpu) if you only want to look around, or go straight to [your own hardware](#run-it-on-your-hardware).

## What you need

| Machine | Engines published for it |
|---|---|
| DGX Spark and other GB10 machines (`linux/arm64`) | every engine in the index except the two for Macs |
| Linux PC or workstation with an NVIDIA GPU (`linux/amd64`) | vLLM, SGLang and llama.cpp (their `default` builds) |
| Apple silicon Mac (`darwin/arm64`) | llama.cpp, MLX, and Apple's own model on macOS 27 |

- **Python 3.10 or newer** on the machine that runs the control plane. `spark-pulse install` makes a systemd service, so it works on Linux only, and the control plane has been run only on Linux (a Spark or a PC). A Mac [joins as a node](joining.md) of that control plane and runs its engines directly, with no containers.
- **On Linux, Docker or Podman with the NVIDIA Container Toolkit**, usable by the user Spark Pulse runs as. (Podman 6.2.0 cannot start a GPU engine when rootless; 6.2.1 can.)
- **Network access** the first time, for the engine index, the engine image and the model.

A recipe written for a Spark's 128 GB of shared memory may not fit a card with less memory of its own. The Recipes page marks those as not running here and says why.

Multi-node runs have been tested on two DGX Sparks. A PC with an RTX 4090 laptop GPU, WSL2 included, has been tested. A discrete Blackwell card has not.

## Install

Spark Pulse installs as a tool with [uv](https://docs.astral.sh/uv/), which keeps it in its own environment and puts `spark-pulse` on your path.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install spark-pulse
```

Skip the first line if `uv` is already installed. Open a new terminal afterwards so the shell finds `uv` and `spark-pulse`.

To upgrade later, run `uv tool upgrade spark-pulse` and restart the service (`spark-pulse stop-service`, then `spark-pulse start-service`, with `--user` for a user service).

### Without uv

With pipx:

```bash
pipx install spark-pulse
```

Or in a virtual environment you make yourself:

```bash
python3 -m venv ~/spark-pulse-venv
~/spark-pulse-venv/bin/pip install spark-pulse
```

DGX OS and Ubuntu refuse a plain `pip install` because it could break the system's own Python packages. `--break-system-packages` overrides that and is not recommended.

## Try it with no GPU

Simulation runs the whole app against two simulated machines: a GB10 that reports `[N/A]` for GPU memory like the real one, an in-memory Docker, and a model catalogue. Nothing is downloaded and every run is a stand-in engine that gives made-up answers.

```bash
SIMULATION_MODE=1 uvx spark-pulse start
```

`uvx` runs it without installing it. Open <http://localhost:8100>. Then go to [Get a first answer](#get-a-first-answer).

The simulated state lives inside the installed package, so it survives a restart. `SPARK_PULSE_SIM_PROFILE` picks another machine and `SPARK_PULSE_SIM_FLEET` another fleet. [Configuration](../reference/configuration.md) lists them.

## Run it on your hardware

On a Spark or a Linux PC, install it as a service. A user service needs no root:

```bash
spark-pulse install --user
spark-pulse status --user
```

It answers on <http://localhost:8100> on that machine. To keep a user service running when nobody is logged in, run `loginctl enable-linger $USER` once. `spark-pulse install` without `--user` makes a system service and needs root. To try it in the foreground first, run `spark-pulse start`.

The control plane listens on loopback only. From another computer, tunnel to it with `ssh -L 8100:localhost:8100 user@spark-01`, or turn on sign-in before you open it to the network: [Authentication](../authentication.md).

The control plane runs an agent for its own machine, so that machine is already a node. To add a second Spark, a PC or a Mac, see [Joining a node](joining.md). Joining is optional for a first answer.

For a model that needs a Hugging Face login, open **Settings**, then **General**, and enter the token. It is stored in a file only you can read, and only its last four characters are ever shown again.

## Get a first answer

1. Open **Recipes** and click **Qwen2.5-0.5B-Instruct**. It is small and shares a node with other runs.
2. Press **Deploy** in the panel that opens. **Deploy options** sets the nodes, the port and the GPU memory, and **Preview** shows the engine, image, model, command and the pre-flight verdict before you start. The recipe's own defaults are fine for now.
3. The panel closes and the recipe's row reads *Running*. On real hardware, if the model is not downloaded the deploy offers **Download and deploy** first. If the engine image is missing, the run reads *Pulling* while it moves. The engine image is large, so the first deploy takes a while, and later ones skip it.
4. Open **Runs**. The run is under **Live**. It is ready when its phase reads *Running*.
5. Open **Playground**, pick the run, write a message and press Enter. The answer streams in, with the first-token time and tokens a second under it.

If the answer arrives, the engine, the model and the network path between them work. **Check this model** on the same page sends one small request and says whether it looks right.

## Next

- [Deploying a model](deploying.md): ports, sharing a node, several nodes, stopping.
- [Recipes](recipes.md): find one, install a collection, write your own.
- [Benchmarks](benchmarks.md): measure how fast a run is.
- [A tour of the UI](tour.md).
