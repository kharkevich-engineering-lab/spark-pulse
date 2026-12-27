---
title: NVIDIA PCs
description: Run Spark Pulse on a Linux PC or workstation with an NVIDIA GPU, with Docker or rootless Podman, or under WSL2.
---

Spark Pulse is written for the DGX Spark, but a Linux machine with an NVIDIA card can be a node, or the whole install. Engines are published for `linux/amd64`: vLLM, SGLang and llama.cpp, in their `default` builds.

## What was tested

| Machine | What ran |
|---|---|
| An x86-64 laptop with an RTX 4090 Laptop GPU (16 GiB), rootless Podman 6.2.1 | vLLM, llama.cpp, an embedding model, a benchmark, a control-plane restart with a run serving. SGLang started after two settings changes (below). |
| The same laptop under WSL2, rootful Docker | vLLM serving. |

A **discrete Blackwell card was not tested.** A card of that family should work with the same steps, but nothing here was measured on one. A desktop RTX 3060 was not tested either.

## What you need

- **An NVIDIA driver** that `nvidia-smi` answers on. The doctor's `gpu-driver` check reads it.
- **The NVIDIA Container Toolkit.** The doctor's `gpu-toolkit` check reads `nvidia-ctk` and warns when the CDI spec is stale.
- **A container runtime** the user Spark Pulse runs as can reach: Docker, or rootless Podman with CDI.
- Python 3.10 or newer to install Spark Pulse.

### Docker

Put the user in the `docker` group, and install the toolkit's Docker runtime as its instructions say. The agent connects to `/var/run/docker.sock`, or to `DOCKER_HOST` when that is set. The doctor's `docker-socket` check says what it found and whether the group is missing.

### Podman, rootless

The agent tries `/var/run/docker.sock` first, then `$XDG_RUNTIME_DIR/podman/podman.sock`. With rootless Podman, start the user socket:

```bash
systemctl --user enable --now podman.socket
```

A GPU reaches a Podman container through a CDI spec, so generate one on the node:

```bash
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
```

Without a spec that names a GPU, a run is refused with `this node runs Podman and no CDI spec names a GPU`. Regenerate the spec after a driver update; the doctor warns when it is stale.

**Podman 6.2.0 cannot start a GPU engine when rootless; 6.2.1 and later can.** Under 6.2.0 every start fails with `failed to set MOUNT_ATTR_IDMAP` (or, with crun, `mount_setattr … Operation not permitted`). Some rolling distributions still ship 6.2.0. Upgrade Podman.

**The open-files limit.** The agent asks for 1,048,576 open files (`docker.nofile_limit`). Rootless Podman cannot go past the user's hard limit, which is often 524,288. Then a start fails with `crun: setrlimit RLIMIT_NOFILE: Operation not permitted`. Read the limit with `ulimit -Hn` and set the same number or lower:

```bash
curl -X PUT http://localhost:8100/api/settings \
  -H 'Content-Type: application/json' \
  -d '{"docker": {"nofile_limit": 524288}}'
```

Docker's daemon runs as root, so a Docker node does not meet this.

## Install

On the PC:

```bash
python3 -m venv ~/spark-pulse
source ~/spark-pulse/bin/activate
pip install spark-pulse
spark-pulse install --user        # the control plane and this machine's own agent
```

Use `spark-pulse install --user` for a user service, which suits rootless Podman. See [Getting started](getting-started.md) for the rest. To keep the PC as a node of another control plane, [join it](joining.md).

## WSL2

Under WSL2 the Windows driver provides the GPU. The same install works inside the Linux distribution, with these differences, measured on one laptop:

- GPU readings come through the Windows driver. 38 of the 50 NVML calls the product uses answer, against 41 natively. **No GPU events** (Xid errors) are reported, the per-process GPU lists are empty, and root can set nothing.
- Each GPU poll costs about 37 ms, against 2 to 3 ms natively.
- eBPF loads and attaches as on a native kernel.

The full table is in [NVML support](../research/nvml-support-matrix.md).

## What fits

A card has its own memory, unlike a Spark's 128 GB shared pool. A recipe written for a Spark may not fit.

- **Recipes** shows a fit verdict per recipe for each node, by memory. Look at it before you pull an image: it says, for example, that a model needs about 58 GB and the node has 17.
- The deploy pre-flight's **GPU memory** line is an estimate and warns, but does not block. It reads `<model> looks too big for <node>: about N needed … against M free` and names the cheapest changes: a shorter `max_model_len`, fewer `max_num_seqs`, or tensor parallelism across more nodes.
- If another run is on the card, the **Shared memory** line fails when the budgets do not add up, and says how far to lower `gpu_memory_utilization`.
- A quantized GGUF build of a model fits where the original does not. llama.cpp runs one.

## Engine notes

- **SGLang's profile asks for `/dev/infiniband`**, which a PC does not have. If the start fails with `stat /dev/infiniband: no such file or directory`, set `docker.devices` to an empty list in Settings.
- **SGLang's profile can point `HF_HOME` at root's home.** If its first start fails with `PermissionError at /root/.cache/huggingface/token`, set `engines.sglang.env.HF_HOME` in your recipe to your own cache path.
- **The engine runs as you**, not root. Its caches under `~/.cache` are yours. Engine files left by an old root-owned run show up in the doctor as engine cache ownership.
- A model is downloaded as a whole repository unless the recipe narrows it. A GGUF repository can hold many quantizations.
- Your desktop uses some of the card's memory. The pre-flight reads what is free, so it sees that.
