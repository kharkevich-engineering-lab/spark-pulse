# Spark Pulse

[![PyPI](https://img.shields.io/pypi/v/spark-pulse)](https://pypi.org/project/spark-pulse/)
[![Python](https://img.shields.io/pypi/pyversions/spark-pulse)](https://pypi.org/project/spark-pulse/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/kharkevich-engineering-lab/spark-pulse/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-site-informational)](https://spark-pulse.kharkevich.com/)

**Run AI models on your own machines, from your browser: NVIDIA DGX Spark, PCs with an NVIDIA GPU, and Apple silicon Macs.**

Pick a recipe and press Deploy. Spark Pulse checks that the model fits, downloads what is missing, starts the engine and watches it until you stop it.

![A running model in Spark Pulse, with its speed, load and recent events](https://raw.githubusercontent.com/kharkevich-engineering-lab/spark-pulse/main/docs/assets/screenshots/jobs.png)

## What you get

- **Many engines, one way to run them:** vLLM, SGLang, llama.cpp, TensorRT-LLM and more, for chat, embeddings, images, video, speech and music.
- **Problems found before the start:** memory, ports, the image and the model are checked first, and you are told what is wrong.
- **One machine or several:** add a node from the browser, mix Sparks, PCs and Macs, and split a model too big for one Spark across two.
- **Fast copies:** nodes pass models to each other directly. 31 GB takes about a minute between two Sparks.
- **Health at a glance:** GPU, memory, power and errors for every node, and a doctor that finds faults and repairs what it can.
- **Memory left for models:** each machine runs a small agent written in Rust. With monitoring and repairs it uses about 70 MB, measured on a DGX Spark.
- **An assistant of your own:** ask one of your running models about your machines, and let it do the work. It asks before a change that matters.
- **Automation:** a command line, a REST API and an MCP server for AI assistants.

Recipes, mods and engine images from [spark-vllm-docker](https://github.com/eugr/spark-vllm-docker) work here too.

## Where it runs

| Machine | Engines |
|---|---|
| **NVIDIA DGX Spark** and other GB10 machines | All of them, except the two for Macs |
| **Linux PC or workstation (x86-64) with an NVIDIA GPU**, Blackwell cards included | vLLM, SGLang, llama.cpp |
| **Mac with Apple silicon**, joined as a node | llama.cpp, MLX, and Apple's own model on macOS 27 |

Linux machines run engines in containers, so they need Docker or Podman with the NVIDIA Container Toolkit. A Mac runs them directly and needs neither.

## Try it without a GPU

This runs the whole app with simulated machines. It needs [uv](https://docs.astral.sh/uv/).

```bash
SIMULATION_MODE=1 uvx spark-pulse start
```

Then open <http://localhost:8100>.

## Install it

On a Spark, or on a Linux PC with an NVIDIA GPU:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # skip it if you have uv
uv tool install spark-pulse
spark-pulse install --user
```

Open a new terminal after the first line, so that it finds `uv`.

It runs as a service and answers on <http://localhost:8100> on that machine. [Getting started](https://spark-pulse.kharkevich.com/docs/guide/getting-started/) covers the first model, and [joining a node](https://spark-pulse.kharkevich.com/docs/guide/joining/) adds another machine, a Mac included.

## Learn more

- [A tour of the UI](https://spark-pulse.kharkevich.com/docs/guide/tour/)
- [How it works](https://spark-pulse.kharkevich.com/docs/architecture/overview/)
- [Configuration](https://spark-pulse.kharkevich.com/docs/reference/configuration/), [CLI](https://spark-pulse.kharkevich.com/docs/reference/cli/), [API](https://spark-pulse.kharkevich.com/docs/reference/api/) and [MCP](https://spark-pulse.kharkevich.com/docs/reference/mcp/)
- [Development](https://spark-pulse.kharkevich.com/docs/development/)
- [Questions and bugs](https://github.com/kharkevich-engineering-lab/spark-pulse/issues)

[MIT licensed](https://github.com/kharkevich-engineering-lab/spark-pulse/blob/main/LICENSE). Not affiliated with NVIDIA; NVIDIA and DGX are its trademarks.
