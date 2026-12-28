---
title: Macs
description: Add an Apple silicon Mac as a node and run a model on it, from joining to memory, sleep and the limits.
---

An Apple silicon Mac can be a node. Its agent runs as your own launchd job, and an engine runs there as a plain process, with no container. This page takes a Mac from nothing to a running model.

One Mac mini was tested. Several Macs used together were not.

## What you need

- An Apple silicon Mac (`darwin/arm64`) running macOS 14 or later. An Intel Mac has no agent and is refused by name. Apple's own model needs macOS 27.
- A control plane the Mac can reach: its web port (8100), 8110 and 8111. The control plane's address must be one the Mac can use, not loopback.
- `curl` and `shasum`, which every Mac has.
- For the browser install: **Remote Login** turned on in System Settings, Sharing.
- Nothing else. No Docker, no NVIDIA stack, and no sudo for the agent itself.

## Join the Mac

Use either way in [Joining a node](joining.md). The join command suits a Mac best, since you run it in a Terminal on the Mac as your own user.

```bash
spark-pulse node join-token --name mac-01 --helper
```

Run the printed command on the Mac and paste the token at the prompt. Then admit the node on **Nodes**.

`--helper` also installs the [privileged helper](#the-helper), but only if `sudo` works without a password there. Otherwise the Mac joins without it and says so; install the helper later (below).

The agent is a launchd job, `com.sparkpulse.agent`, under your account. Its files are in `~/Library/Application Support/spark-pulse/`, and its log is `~/Library/Logs/spark-pulse/agent.log`.

## Start at boot

launchd loads your job when you log in. A Mac that restarts and has nobody log in stays offline. To fix that, the agent installs one root-owned file, `/Library/LaunchDaemons/com.sparkpulse.agent.boot.plist`, which only loads your own job at boot. It needs `sudo` once.

The easiest way is the doctor. Its **Starts at boot** finding on the node's page has a repair, which runs over SSH with `sudo`. Or run it on the Mac:

```bash
"$HOME/Library/Application Support/spark-pulse/agent/current/bin/spark-pulse-agent" install --boot-only
```

With FileVault on, a Mac still waits for a password after a reboot before macOS, and so anything of ours, starts. Automatic login also counts as starting at boot.

## What runs on a Mac

A run needs an engine that has a build for the Mac. A run is never placed on a Mac nobody named: choose the Mac as the node in the deploy dialog.

| Engine | What it is |
|---|---|
| llama.cpp | GGUF models, on the GPU through Metal. |
| MLX | MLX models. It runs only on a Mac. |
| Apple's own model | The language model macOS 27 ships, served as a chat endpoint. |

Which engines the Mac sees comes from your engine index. An engine that has no Mac build is not offered for a Mac.

Each run is a launchd job under the sandbox: it may write to its own folder, the engine's caches and Metal's shader cache, and read the model caches, and the network is open. It does not see the hub token. Engine builds are downloaded once to `~/Library/Caches/spark-pulse/engines/` after their checksum is verified, and runs log to `~/Library/Logs/spark-pulse/runs/`.

A restart of the agent leaves a run serving, since launchd owns it. A Mac that was restarted shows its runs as exited.

### Apple's own model

Apple's terms are accepted by you, once, on the Mac:

```bash
fm license --show
sudo fm license
```

The recipe sets `model: none`. Spark Pulse fronts `fm` with a small server on the run's port to fill its gaps: `max_tokens` is passed on, a request with tools is refused, a request that does not ask for a stream gets none, and a prompt over 8,192 tokens is a clear 400. Requests that arrive together are answered one after another. If the model cannot be served, the pre-flight and the start both say why: macOS too old, terms not accepted, or what macOS reported.

## Memory and the wired limit

A Mac's CPU and GPU share one pool, and macOS limits how much of it the GPU may keep resident. Spark Pulse plans against that limit, not against the Mac's total.

- The pre-flight's **GPU memory** line says what the model needs and what the GPU can use. A run needs what one like it was seen holding, or what its recipe says, and never less than the size of the model's files. If that is more than is left, it is blocked. The context is not sized, so a model that fits can still run short later.
- Just before the start, the launch gate checks again. While macOS reports **critical** memory pressure, the start waits, and fails with `macOS still reports critical memory pressure after 90s` if that does not pass. At **warning**, which a small Mac in use often shows, the numbers decide.
- A Mac has no page cache to drop, since macOS already counts it as available.

To give the GPU more, raise the wired limit. On the node's **Hardware** tab, in the GPU memory section, choose **Change**, enter a limit in GB and **Apply**. **Let macOS choose** sets it back. The same is `POST /api/nodes/{id}/gpu-wired-limit` with `{"limit_mb": 24576}`, where `0` gives the choice back to macOS.

The helper keeps the bounds: at least half the Mac's memory, and at most all of it except the larger of 3 GB and an eighth. It writes `iogpu.wired_limit_mb`, and applies the figure again after each reboot, because macOS forgets it. This needs the helper.

## The helper

On a Mac the helper is one LaunchDaemon. It sets the wired limit, turns sleep off, drops caches when macOS reports critical memory pressure and samples the GPU clock. A Mac works without it and gives those up. Install it with `--helper` on the join command, from **Install** in the node page's Helper section (over SSH with the sudo password you type), or on the Mac:

```bash
sudo "$HOME/Library/Application Support/spark-pulse/agent/current/bin/spark-pulse-agent" install-helper
```

It updates over the stream like a Linux helper.

## Sleep

A Mac that sleeps leaves the cluster, and its runs stop being reachable. The doctor's **Sleep** check warns when the Mac sleeps by itself. Its repair turns sleep off on mains power only (`sudo pmset -c sleep 0`). It goes through the helper, else over SSH with `sudo`, else it prints the line. Never set any number but 0 remotely: a Mac left idle for longer than that sleeps at once.

## The doctor on a Mac

| Check | What it says |
|---|---|
| `unit` | Whether the launchd job is running. Repaired by starting it again over SSH. |
| `disk`, `clock`, `model-disk` | The same as on Linux. |
| `memory-pressure` | macOS's own verdict: normal, raised or critical. It shows the share of memory available beside it and does not judge that share, since a Mac keeps little free on purpose. |
| `sleep` | Whether the Mac sleeps by itself. Fixable as above. |
| `boot` | Whether the agent comes back after a reboot nobody logs in after. Fixable as above. |
| `helper-actions` | How its helper stands. |

Everything about containers, ConnectX and engine caches is not shown, since a Mac has none.

## Limits

- No containers, no ConnectX fabric, no recipe mods.
- One Mac per run. Runs that span nodes are not offered.
- A Mac has no temperature reading. Power comes from the GPU's own energy counter and is absent where macOS does not give it. A thermal state of four levels replaces a temperature. The per-process list shows GPU time, not memory, and offers no kill.
- A fingerprint is the Mac's serial number alone; a Mac whose serial cannot be read has none.
- Tested: one Mac mini. Not tested: several Macs together.
