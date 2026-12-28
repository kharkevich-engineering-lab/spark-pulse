---
title: Engines
description: See which engines exist, which nodes hold their images, pull and remove images, and add an engine index.
---

An **engine** is the program that serves a model (vLLM, SGLang, llama.cpp and others) plus the published container image it runs from. A Mac runs an engine as a program with no container. A recipe names an engine, or an exact variant such as `sglang/clef`, or takes the default.

**Engines**, under Library, shows what exists, which nodes hold each image, and lets you pull or remove one.

## The engines

Which engines exist is decided by the **engine index**, not by the release you installed. The default index publishes:

- `vllm`, `sglang`, `llama-cpp`, `trtllm`, `modular-max`, `atlas` and `tensorfold` for language models.
- `sglang-diffusion` and `vllm-omni` for pictures and video, and `vllm-omni` again for speech and music. `ace-step` makes music.
- Two for [decisions](deploying.md#what-a-recipe-serves): the `sglang/clef` variant and `laya`.

An engine can have several **variants**: `llama-cpp/default` and `llama-cpp/prism` are one engine with two images. Which engines are offered on your fleet depends on what is published for the platform of your nodes (see [Getting started](getting-started.md#what-you-need)). Published for x86-64 are vLLM, SGLang and llama.cpp.

A fresh install has no engines until the first fetch of the index lands, which takes seconds with a network. After that the last fetched copy is kept, so a restart without a network still has every engine it had.

## The page

Each row shows the engine and variant, its version, the image, its status (*On nodes*, *Available*, *Update*, *Not pulled*), its size and an **Enabled** switch.

- **Update** means the tag now points at a newer image than the one on disk (*newer digest published*). **Pull** updates it.
- **Expanding a row** asks every node whether it holds the image, with its digest. A node that could not be asked reads *could not ask*, never *absent*. "We could not ask" is not a reason to pull 26 GB again.
- **Pull image** takes any OCI reference. **Pull** on a row pulls that engine's image. Copying an image to other nodes asks which ones first.
- **Delete** removes an image from the nodes you pick and says how much it frees. Pulling it again can take tens of minutes.
- The **Enabled** switch turns an engine off for deploys. The last enabled engine cannot be switched off, because nothing could then be deployed.
- An engine marked *no image published* is listed but not offered. One marked *never verified on hardware* has no recorded run on a real machine.

## Spanning nodes

Not every engine can span nodes. What each does when a run has several:

| Engine | What each rank does |
|---|---|
| vLLM | every rank runs `vllm serve` with the node's rank and the head's address. Ranks above zero are headless. |
| SGLang | every rank runs the launch server with its rank and the distributed-init address |
| llama.cpp (`prism` variant) | workers run `ggml-rpc-server`. Rank zero runs `llama-server` and is told every worker's address. It is the only rank that loads the model |
| the rest | one node. A second is refused at plan time, with why |

For llama.cpp, the head connects to each worker when it loads the model, so workers start first. Before the head starts, the control plane waits up to 90 seconds for each worker's port, because a head that cannot reach a worker would carry on and serve from one machine while the run says two. The worker addresses are the fabric addresses when a verified fabric configuration shares a `/24` with the head, and the registered ones otherwise. The deploy preview warns when a run fell back to the slower network.

An engine that does not claim a size is not offered for it: `solo` is one node, `cluster` is two, and `mesh` is three or four. Three and four nodes have not been measured.

## Where images come from

An **index** is an OCI artifact that lists the published engine images, their digests and each engine's full description. The default is `ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/index:latest`.

The **Sources** tab (`/engines#sources`) holds:

- **Engine indexes**: one OCI reference, or the path to an `index.yaml`, per line. Each shows how many engines it published and when, or why its last fetch failed. **Refresh** fetches now. **Use the default index** puts the shipped one back. With `SPARK_PULSE_ENGINE_INDEXES` set, the environment decides and the field is read-only.
- **Default engine**: used by a recipe that names none.
- **Index cache lifetime**: how long a fetched index is reused.

To add your own engine, publish an index with it and add that index here. An engine with no renderer of its own in this release is started from its description alone, as one process on one node. A description can say it follows an existing engine's dialect, and then it spans nodes the way that engine does. An engine can also name an image somebody else built and say not to build it, which is how `trtllm`, `modular-max` and `atlas` are wired. On a Mac, a description can name a downloadable build: a gzipped tar the node fetches, checks against a hash and unpacks once.

## Distributing images across nodes

The control node runs an image registry, and every other node pulls from it, so a cluster does not pull 26 GB from the internet once per node. **Engines → Sources → Image registry** chooses where it runs: the control plane (the default), a named node, or off, in which case every node pulls from upstream. Registry credentials stay on the control node, and workers pull anonymously from it.
