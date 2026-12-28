---
title: Troubleshooting
description: "What a message means and what to do, by what you see: runs that do not start, memory, downloads, nodes, ports, host names and benchmarks."
---

Find the symptom, read the message the product prints, and follow the step. Quotes are the product's own words, with names filled in as examples.

Where the logs are:

| What | Where |
|---|---|
| The control plane | `journalctl -u spark-pulse` (add `--user` for a user service), or `spark-pulse status` |
| An agent on Linux | `journalctl --user -u spark-pulse-agent` on the node |
| An agent on a Mac | `~/Library/Logs/spark-pulse/agent.log` |
| A run | The run's **Logs** tab. A Mac keeps them in `~/Library/Logs/spark-pulse/runs/`. |

The control plane writes plain lines, `LEVEL logger: message`, and the journal stamps them. The level is `info` unless `SPARK_PULSE_LOG_LEVEL` (or `log_level` in the settings file) says `debug`, `warning` or `error`. A control plane with nothing to report writes only its start-up lines. Its access log leaves out the reads that worked (successful `GET`, `HEAD` and `OPTIONS`) and keeps every request that failed (status 400 and above) and every `POST`, `PUT`, `PATCH` and `DELETE`, so a stop or a delete is still in the journal. Every line, a traceback included, passes a redaction that hides the value of a credential flag (`--api-key X`), a password in a URL (`user:password@`, `:password@`), a value named like a credential (`token=`, `password:`, `api_key=`, `secret=`; `max_tokens` and `tokenizer` are not credentials and are left alone), `Bearer` and `Basic` headers, the shape of a Hugging Face, OpenAI, GitHub or AWS token and of a JWT, and the values a database error carries (the database engine is told not to include them at all). A line is cut at 2000 characters before it is read, so a very long line costs nothing. It is a net for what has a name or a known shape: a secret written into a free sentence with neither is not caught, so nothing is logged on purpose that could hold one. The detailed health answer gives an error as its type and its first line, redacted the same way. A failure that repeats on every pass is logged once and again only after it has cleared and come back. Set `debug` for a short while to see every pass.

The control node's own agent writes into the same log, each line prefixed `[control agent]`, at most 30 lines a minute (a line saying how many were left out follows a busier minute).

## Spark Pulse itself is not working

The Overview shows one line, **Spark Pulse itself is not working properly**, when the control plane finds something wrong with itself. It names the first thing and how many more there are, and it goes away on its own once they clear. The detailed answer is **GET** `/api/health` (the MCP tool `get_control_plane_health`), behind the same sign-in as the rest of the API. `/health` itself stays a bare liveness answer for load balancers and the installer.

| The line says | What it means | What to do |
|---|---|---|
| The database does not answer | A read of the state database failed. The answer's `database.error` has the reason. | Check the disk and, for PostgreSQL, the connection. The control plane keeps trying. |
| The *name* task has stopped running | A background task (the reconciler, a sampler, the updater) has said nothing for three of its periods plus the longest a single step of it may take (a minute for most, three minutes for the reconciler's stop of one run, ten for the updaters): it died or is stuck in a call that never returns. A long pass that keeps finishing steps, such as a slow stop of a run, is not stuck. | Read the log for the last error of that task, then restart the control plane. `loops[].last_error` has it too. |
| The *name* task keeps failing | Its last pass raised. The loop goes on and tries again. | The log line has the cause, written once. |
| The agent on this machine keeps stopping | The control node's own agent died three times in a row (a clean exit right after its start counts as a death too). The control plane starts it again after 1, 2, 5, 15, 30 and then 60 seconds. The line goes once the agent has run for a minute and is connected. | Read the `[control agent]` lines just above for why it died. |
| The agent on this machine is running but not connected | The process is up but has not been on the control plane's stream for two minutes, which covers a normal start and a restart of the control plane. The agent keeps retrying inside its process, for instance when its certificate is refused. | Read the `[control agent]` lines for why it cannot connect. |
| The agent on this machine is not running | It has been down for more than 30 seconds. | The same lines. A control plane whose agent never starts does not finish starting. |

A replica that is not the leader runs none of the tasks and reports none.

## A run does not start

Read the **pre-flight** first. A deploy runs it, and a `blocked` verdict (`Pre-flight blocked this deploy`) refuses the start with the reason and what to do about each line. Its verdicts are `blocked`, `slow` and `ready`. The usual causes:

**`could not reach the agent on spark-02`.** The node is off, unreachable, or its agent is not connected. Open **Nodes**: if it is `dead` or `unknown`, see [A node is offline](#a-node-is-offline-or-awaiting-approval). `the agent on spark-02 is too old to answer the pre-flight's checks` means update that agent (**Nodes**, then **Update**).

**`this node runs Podman and no CDI spec names a GPU, so an engine would start without one`.** Run `sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml` on the node. See [NVIDIA PCs](nvidia-pcs.md).

**A start fails with `failed to set MOUNT_ATTR_IDMAP`.** That is rootless Podman 6.2.0, which cannot start a GPU engine. Upgrade to 6.2.1 or later.

**A start fails with `crun: setrlimit RLIMIT_NOFILE: Operation not permitted`.** Rootless Podman cannot raise the open-files limit past the user's hard limit. Set `docker.nofile_limit` to your `ulimit -Hn` or lower. See [NVIDIA PCs](nvidia-pcs.md#podman-rootless).

**`no matching manifest for linux/amd64`** (Podman: `no image found in image index for architecture amd64`). The engine has no build for this node's architecture. It is not retried. Pick an engine variant with a build for it.

**The engine dies at start with `Permission denied` on a file under `~/.cache/vllm`, `~/.cache/flashinfer` or `~/.triton`.** An older run left root-owned cache files. The doctor's engine cache ownership finding names the directories and repairs them.

**`Operation not permitted` in a Mac engine's log.** The Mac's sandbox refused a path. The run's error lists what an engine may touch. See [Macs](macs.md).

**The engine's own error is far above the end of the log.** The run's error keeps the exception lines above the last 20 log lines under `Root cause:`. Read that first. The last exception above them is always kept, a missing module included. An earlier import failure such as `No module named 'torchcodec'` is left out: engines print those while they probe for optional packages and carry on.

**`CUDA_ERROR_OUT_OF_MEMORY` in `cuDevicePrimaryCtxRetain`, before anything loads, with memory free.** The run's error says the GPU driver could not get memory for its context, with the engine's own line beneath. When the node has free memory, small pieces are the likely cause: a node that has run builds and other runs for a while can have 17 GB free and nothing larger than one 1 MiB block in the zone the driver allocates from (`/proc/buddyinfo`, zone `Normal`). The pre-flight's **Memory shape** line says so before the start. Press **Tidy memory** on the node's page or beside the warning in the deploy form, directly before the start ([the shape of free memory](monitoring.md#the-shape-of-free-memory) says what it does and costs); if the blocks do not come back, reboot the node or run on another one. A run started on a node another run is on does this by itself when the node has no unbroken block (**Settings → Runs**). Automatic placement prefers a node without this problem.

## Out of memory

There are three places memory is checked, and each says something different.

1. **At the plan, before anything is pulled.** The pre-flight's **Shared memory** line fails when the run does not fit beside the runs already on the node. The plan, the pre-flight and the deploy itself give the same numbers and refuse the same run. If you know better, **Deploy anyway** (`skip_memory_fit` in the API) starts it regardless. Example:
   `run inkling holds 85.6 GiB; 21.4 GiB is held outside any run; 11.2 GiB is free and this run asks 14.6 GiB`. The fix it prints is `lower gpu_memory_utilization to 0.09 or less`, or stop a run on the node. For an engine that takes no fraction it says to free memory or run a smaller or more tightly quantized build.
2. **An estimate.** The **GPU memory** line warns, but does not block: `<model> looks too big for spark-01: about 58 GB needed (41 GB of it KV cache at 131,072 tokens) against 17 GB free`. Lower `max_model_len` or `max_num_seqs`, or raise the tensor parallel size so the weights spread over more nodes.
3. **Just before the engine starts.** A pull can fill a Spark's shared memory with page cache, so the launch asks again, drops the cache, and waits up to 90 seconds. Then it fails with:
   `not enough free memory on spark-01 to start the engine: it asks 0.12 of 121.6 GiB (14.6 GiB) and 11.2 GiB is free after waiting 90s (run inkling holds 85.6 GiB; 21.4 GiB is held outside any run). To start it, lower gpu_memory_utilization to 0.09 or less, or stop a run on this node`.
   A node that cannot be asked is let through, and the engine's own check decides.

**`Free memory on device … is less than desired GPU memory utilization`** is vLLM saying the same at its own start. Lower the fraction, or stop what holds the memory (the run list shows who holds how much).

**A Mac:** `macOS still reports critical memory pressure after 90s`. Close applications or stop a run on that Mac, then start again. If a run ended with `SIGKILL`, it was most likely out of memory. See [Macs](macs.md#memory-and-the-wired-limit).

**Memory seems held by nothing.** The page cache counts as used on a Spark. [Monitoring](monitoring.md#memory-the-system-holds) shows what the OS holds, and the doctor can free some of it.

## An engine image or a model does not download

**`could not pull image <ref> on spark-02 after 3 attempts: … — 2.90 GB of 26.00 GB (11%) transferred`.** A pull that died part-way is a link that gave out; the retry resumes finished layers. A pull that died with `no bytes transferred` is a registry that never answered. Check the node's route to the registry.

**`the registry went silent`.** The node's watchdog saw no bytes at all for its window: a dead connection, not a slow one. Check the link or the proxy, then deploy again.

**`<ref> is not on spark-02, no image registry is kept, and spark-02 cannot reach <registry>`.** The node has no way to the registry. Give it outbound access, or [host an image registry](../reference/configuration.md#image-registry) on one node and seed it with `POST /api/images/sync`.

**`Not enough free disk space: 8.2 GB available, 26.1 GB required at <path>`.** Free space on that disk, or move the model cache. The doctor's `disk` and `model-disk` checks report the same.

**A gated or private model fails to download with an authorization error.** Set a Hugging Face token (Settings, or `hf_token` in `secrets.json`; `HF_TOKEN` in the environment wins) and accept the model's terms on Hugging Face. A token is sent only to Hugging Face, or to the `HF_ENDPOINT` the server started with.

**A model shows as partial.** Not all of its files are on that node. The pre-flight says so and the deploy copies what is missing before any rank starts. A partial copy fails at load, not at start, so do not skip the copy.

## A node is offline or awaiting approval

| What you see | What it means | What to do |
|---|---|---|
| State `dead` or `unknown`, `could not be asked` | The control plane cannot reach its agent. The page keeps the last reading and its age. | On the node: is the machine on, is the agent's unit running (`systemctl --user status spark-pulse-agent`; on a Mac `launchctl print gui/$(id -u)/com.sparkpulse.agent`)? Can it reach the control plane on 8110? Run the doctor. |
| A Mac that is offline after a restart | Nobody logged in, so launchd never loaded the agent. | The doctor's **Starts at boot** repair. See [Macs](macs.md#start-at-boot). |
| A Mac that goes offline by itself | It went to sleep. | The doctor's **Sleep** repair. |
| `node is awaiting approval; an operator must admit it` | The node enrolled and no one admitted it. It gets no runs. | **Admit** it on Nodes (Awaiting approval), or **Deny** it. |
| `node is not enrolled` | The control plane has no record of this identity. The node was removed, or the control plane's database was restored from before it joined. | Mint a new join command and run it on the node. See [Joining again](joining.md#joining-again). |
| The agent refuses the control plane, and logs a message about the cluster | The control plane's CA changed, for instance after a lost cluster key. | Join the node again with a fresh command. See [the HA runbook](ha-runbook.md#a-lost-cluster-key). |
| An agent that stays on an old version | An update was rolled back, or the agent is too old to update itself. | `rolled_back` in `GET /api/nodes` names it. Press **Update**, or reinstall from the browser. See [Nodes](nodes.md#the-agents-version). |
| A node refused after a control plane restore, with a message naming a jump too large | The node saw a newer term than the backup. | On the node, `spark-pulse-agent --reset-epoch`. See [Backups](backups.md#restoring). |

An action on an awaiting node (install, update, doctor, edit) is refused until you admit or deny it.

## A node was denied after a hardware change

The agent log and the node's page say `hardware fingerprint changed; the node may be reimaged`. The control plane compares each connection with the fingerprint it recorded at enrolment, and refuses a node whose hardware differs under an accepted identity. A reimaged machine is the case it guards against.

The fingerprint is the permanent MAC addresses of the physical network cards plus the board serial where one is readable. A new network card, or a motherboard swap, changes it. Rebooting, installing Docker or Podman, and a kernel upgrade do not.

If you meant the change, join the node again: mint a new command (**Join command**) and run it on the node. The join takes over the old row and keeps its settings. If you did not mean it, a different machine is answering as that node, and you should find out which.

## A port is already in use

**`8000 is already bound on spark-02`** (the pre-flight, as a failure). The launch binds that port on the node and will fail. Find the holder on the node with `sudo ss -ltnp 'sport = :8000'` and stop it, or pick another API port with the run's `port` parameter. A recipe's port is a preference and the planner moves it; a port you pass is a pin and is kept. The other ports (the rendezvous port for a multi-node run) come from the engine spec, so changing one means a different engine variant.

**`<port> is bound on spark-02, but at one node the engine … never binds its rendezvous port`.** A warning only. It matters when you add a second node.

**The control plane does not start because its own port is taken.** `spark-pulse start --port 8101`, or set a different port at install with `spark-pulse install --port 8101`.

## The UI says Host is not one this server answers to

While sign-in is off, a request is refused with HTTP 421 when its `Host` is not a name this machine is known by:

`Host 'spark.example.com:8100' is not one this server answers to while sign-in is off. To allow it, add "spark.example.com" to allowed_hosts in ~/.config/spark-pulse/settings.json (for example "allowed_hosts": ["spark.example.com"]) and restart, or set SPARK_PULSE_ALLOWED_HOSTS=spark.example.com. Or use the machine's IP address, or set external_url. Turning sign-in on removes this check.`

Use the machine's IP address or its short or `.local` name, or add the name as the message says and restart. [Security](security.md#what-a-browser-may-do-while-sign-in-is-off) explains the rule.

Two neighbors: **`Cross-origin request from <origin> refused`** (403) is the browser rule for state-changing requests from a page on another site. List the origin in `cors_allowed_origins` if it is yours. **`Refusing to bind '0.0.0.0' with authentication disabled`** is the service refusing to start on a network address with sign-in off; see [Security](security.md#listening-on-the-network).

## The GPU looks busy with nothing running

After a run is stopped, an idle GB10 can stay at 96 percent, performance state P0 and full clock for hours, with no process on the GPU. Spark Pulse only repeats what `nvidia-smi` says, so an empty node reads as busy.

This was measured on two Sparks. It follows an engine killed in the middle of work: 8 of 12 kills left it stuck, and none of 11 clean exits did. A stop gives the engine 2 seconds before it is killed, and SGLang needs about 19 seconds to exit on its own, so a stop of a busy engine is a kill.

One clean CUDA job clears it. Run a short one on the node, in any image that has PyTorch:

```bash
docker run --rm --gpus all --entrypoint python3 <an image with torch> \
  -c 'import torch; x=torch.ones(1024,1024,device="cuda"); print(float((x@x).sum()))'
```

Five seconds after, the clocks fall back. The driver is the cause, not Spark Pulse: plain containers do the same. The doctor's `gpu-xid` check is separate; it reports real GPU errors.

## A benchmark or the Playground fails

**`llama-benchy is not installed on the control plane`** (503). The message ends with the command to run. For an install made with uv it is `uv tool install 'spark-pulse[benchmarking]'`; a new `uv tool install` replaces the extras, so name every extra you use, for example `'spark-pulse[benchmarking,postgres]'`. For a pip install it names the interpreter. Only a chat benchmark needs the tool.

**`benchmarking is disabled; turn it on in Settings → General`** and **`the playground is disabled; turn it on in Settings → General`** (409). Turn the feature on.

**`every request failed, so nothing was measured: …`.** The benchmark ran and the engine refused every request. The text after the colon is the first refusal the tool printed, such as an HTTP 400. Fix that on the engine or the recipe, then run it again.

**`interrupted: the control plane stopped before this benchmark finished; start it again`.** A restart ended it. Start it again.

**`run inkling serves embedding: …`** (409). That kind of run has no driver of the kind you asked for. The message names which kinds can be measured.

**Playground: `run inkling is not ready yet: wait until it is running`.** Wait for `running`. It needs the run to have answered its readiness check.

**`run inkling serves image, not chat: use the image panel`.** The panel and the run's kind differ. Use the matching panel. A long job (video, music) is not offered in the Playground; see [Playground](playground.md).

**`the engine did not answer: ReadTimeout`** (502). The engine is up but slow or stuck. Check its logs. **`N playground requests are already running; wait for one to finish`** (429) is the cap on requests in flight. **`that recording is larger than 25 MB`** (413) is the limit for audio.

If a message here is not the one you see, the run's **Logs** and the node's **Doctor** are the next places to look.
