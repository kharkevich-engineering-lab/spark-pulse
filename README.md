# Spark Pulse

[![PyPI](https://img.shields.io/pypi/v/spark-pulse)](https://pypi.org/project/spark-pulse/)
[![Python](https://img.shields.io/pypi/pyversions/spark-pulse)](https://pypi.org/project/spark-pulse/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/kharkevich-engineering-lab/spark-pulse/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-site-informational)](https://kharkevich-engineering-lab.github.io/spark-pulse/)

**Run AI models on NVIDIA DGX Spark, on one machine or a cluster, from your browser.**

Pick a recipe and press Deploy. Spark Pulse checks that the model fits, downloads what is missing, starts the engine and watches it until you stop it.

![A running model in Spark Pulse, with its speed, load and recent events](https://raw.githubusercontent.com/kharkevich-engineering-lab/spark-pulse/main/docs/assets/screenshots/jobs.png)

## What you get

- **Many engines, one way to run them:** vLLM, SGLang, llama.cpp, TensorRT-LLM and more, for chat, embeddings, images, video, speech and music.
- **Problems found before the start:** memory, ports, the image and the model are checked first, and you are told what is wrong.
- **One Spark or several:** add a node from the browser, and split a model too big for one machine across two.
- **Fast copies:** nodes pass models to each other directly. 31 GB takes about a minute between two Sparks.
- **Health at a glance:** GPU, memory, power and errors for every node, and a doctor that finds faults and repairs what it can.
- **Automation:** a command line, a REST API and an MCP server for AI assistants.

Recipes, mods and engine images from [spark-vllm-docker](https://github.com/eugr/spark-vllm-docker) work here too.

## Try it without a Spark

This runs the whole app with simulated machines. It needs Python 3.10 or newer.

```bash
python3 -m venv ~/spark-pulse
~/spark-pulse/bin/pip install spark-pulse
SIMULATION_MODE=1 ~/spark-pulse/bin/spark-pulse start
```

Then open <http://localhost:8100>.

## Install it on a Spark

```bash
python3 -m venv ~/spark-pulse
~/spark-pulse/bin/pip install spark-pulse
~/spark-pulse/bin/spark-pulse install --user
```

It runs as a service and answers on <http://localhost:8100> on that machine. [Getting started](https://kharkevich-engineering-lab.github.io/spark-pulse/#/guide/getting-started) covers the first model, and [joining a node](https://kharkevich-engineering-lab.github.io/spark-pulse/#/guide/joining) the second Spark.

## Learn more

- [A tour of the UI](https://kharkevich-engineering-lab.github.io/spark-pulse/#/guide/tour)
- [How it works](https://kharkevich-engineering-lab.github.io/spark-pulse/#/architecture/overview)
- [Configuration](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/configuration), [CLI](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/cli), [API](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/api) and [MCP](https://kharkevich-engineering-lab.github.io/spark-pulse/#/reference/mcp)
- [Development](https://kharkevich-engineering-lab.github.io/spark-pulse/#/development)
- [Questions and bugs](https://github.com/kharkevich-engineering-lab/spark-pulse/issues)

[MIT licensed](https://github.com/kharkevich-engineering-lab/spark-pulse/blob/main/LICENSE). Not affiliated with NVIDIA; NVIDIA and DGX are its trademarks.
