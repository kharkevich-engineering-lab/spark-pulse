---
title: Deploying a model
description: Start a recipe on one node or several, read the pre-flight check, share a node between runs, and stop a run.
---

A deploy turns a [recipe](recipes.md) into a run: containers on one or more nodes, serving an API. Before it starts anything, Spark Pulse plans the run and checks each node.

## Deploy a recipe

To start a recipe as it is, press **Quick deploy** on its row in **Recipes**. To choose the nodes, the engine or other values first:

1. Open **Recipes** and press **Deploy** on a recipe, or click its row. You can also press ⌘K (Ctrl K elsewhere) and type its name.
2. Under **Where it runs**, leave **Automatic** or choose nodes. Change the engine if you want another one. The rest is under **More options**; an empty field takes the recipe's value.
3. Read the **Preview** beside it. It follows your choices by itself and shows a pre-flight verdict for each node, the memory, the engine, image and model, and the command. Nothing starts yet. **Check again** asks the nodes once more.
4. Press **Deploy**. The button names the nodes the run goes to. The run's own page opens.

![A recipe's page: where it runs on the left, Deploy and its preview on the right](../assets/screenshots/recipe.png)

A recipe that is already running can be deployed again: the page says so and links to the run, and a second copy starts if there is room.

The run is also on **Runs**, under **Live**. Its row shows a phase: *Pulling* while an image or model moves, *Starting* while the engine loads, *Running* once the engine has answered its readiness check, *Stopping* and *Stopped*, or *Error* with the reason. *Running* means readiness was observed, not only that a container exists.

| Option | What it does |
|---|---|
| **Where it runs** | Where the run goes. **Automatic** is the default; or tick the nodes yourself (below). Nodes that do not take new runs are not offered. |
| **Engine** | The engine and variant. The recipe's default is marked. An engine the recipe does not list is greyed out with the reason. |
| **API port** | Empty takes the recipe's port and moves it if taken. A port you type is kept. |
| **GPU memory** | The fraction of the node's memory the engine may take. Empty takes the recipe's. |
| **Tensor parallel, Pipeline parallel** | How the model is split. They follow the nodes you choose (see [One node or several](#one-node-or-several)). |
| **Extra args** | Appended to the engine command. |
| **Model override** | Run another model from the same recipe. |

A recipe that serves pictures, video, speech or music has no GPU memory or parallelism fields. Those engines have no such settings.

## Where a run goes

![Where it runs: Automatic with its reason, then each node with its free memory and what runs on it](../assets/screenshots/deploy-nodes.png)

**Automatic** is first and chosen unless you pick otherwise. Its line says which node and why, for example `spark-01: 92.2 GB left after the run, has the model and the image`. The server decides, in this order:

1. Only nodes the recipe can run on.
2. A node where the run fits before one where it does not.
3. A node whose free memory the GPU driver can use, before one whose free memory is in pieces too small (see [Troubleshooting](troubleshooting.md)).
4. A node that already has the model and the image, unless another has clearly more room (16 GB more).
5. The node with the most memory left after the run. Room is compared in steps of 4 GB, so two idle nodes that differ by a few hundred MB count as equal.
6. The control node, then the lowest id, on a tie.

Each node is read for at most 20 seconds. One that has not answered by then is treated as unreadable for this choice, so a slow node never holds up the others or other deploys. An unreadable node is chosen only when no node at all could be read, with a warning. When the run fits on none of the nodes that were read, the refusal gives each node's figure and says which one could not be read; a node nobody could ask is never the way out, and the control node is not picked silently.

To choose yourself, tick nodes. Every node that takes runs can be ticked, the control node too. A recipe that runs on one node takes exactly one; a multi-node recipe takes as many as its shape needs, and the first is the leader (rank 0, tagged). The control node stays first when chosen. Each node shows its free memory and what runs on it; a node that could not be read says so rather than showing zero. The group is labelled **Where it runs**, Automatic is a radio button before the nodes' checkboxes, and ticking a node unchecks Automatic, so the state is what a screen reader announces; the line under Automatic is a polite live region.

Under Automatic the form sends the node it showed, marked as automatic. The server decides again at create: when the answer is the same node, nothing changes; when it differs (another run took the room in between), the run goes to the new node and the run's record says which node and why (`placement`), including that the form showed another. A node you ticked is never changed, and two browsers at once are moved, not refused. When the shape needs several nodes, Automatic names them explicitly and they are used as shown. They are nodes of one platform with room for the run; nodes whose fabric ports are recorded come before those without, then the order above decides, and the control node leads when it is one of them.

An API or MCP call that names no nodes is resolved at create, on the node with room, and the answer and the record carry `placement`. A recipe that needs several nodes, or a tensor or pipeline parallel size above one, is not spread for you (one machine can have several GPUs): name the nodes. The choice sticks: a restart, a redeploy, the reconciler and a scheduled deploy never move a run, and a scheduled deploy chooses before its download starts. Asking for the preview on every keystroke is cheap: the form waits half a second after you stop typing, and the server shares one read among identical asks a few seconds apart. A create never takes a shared read.

## The pre-flight check

For every node the run will use, the pre-flight asks whether the container runtime works, the image is there, the port is free, there is disk and memory, and the fabric is fine for a multi-node run. The answer is one of three:

- **Ready.** Nothing to fix and nothing to move.
- **Ready, but slow.** Nothing is wrong, but bytes have to move first: an image to pull or a model to copy. The report says how many.
- **Blocked.** Something would fail anyway, minutes later and after the pull. The deploy is refused with the reason and what to do.

**Deploy anyway** skips the check when you think it is wrong.

After you press Deploy, what a node lacks is fetched first: the engine image is pulled on each node without it, and the model is copied from the control node to each node without a verified copy. Only then do the engine containers start. If a copy fails, the run ends in *Error* naming the node and the reason, and no engine was started.

## When the model is not downloaded

The deploy is not refused. It offers **Download and deploy**: the download runs as a tracked job, and the run starts by itself when it finishes. The run waits under **Runs** with the download's progress. A restart of Spark Pulse in the middle does not lose it. **Cancel** on the waiting run calls it off, after asking whether the download stops too. A download another waiting run needs goes on either way.

Where the download runs follows **Download on**, a setting on [Models](models.md#sources). A recipe can also name extra repositories it needs. They are downloaded and copied in the same way.

## Ports

A recipe's port is a preference. If a node already has something on it, the plan moves the run to the first free port in the range set in **Settings → Runs** (9000 to 9100 by default) and says who held the port. That is how two runs share a node.

A port you type is a pin. It is kept as given, and the pre-flight blocks the deploy if the port is taken. Leave the field empty to take the recipe's.

A node whose free memory is in pieces too small for the GPU driver gets a **Memory shape** warning saying the engine may not start at all, with **Tidy memory** beside it (the pre-flight then runs again); see [Troubleshooting](troubleshooting.md). A node that cannot be asked is not assumed free. The plan says so, and the pre-flight asks again before anything starts.

## Sharing a node

Two runs on one node collide first on a port, then on memory. An engine takes its memory fraction of the node's **total** memory at startup. On a GB10 that is the 121 GiB unified pool. If the memory is not free, the engine refuses after the image is pulled and the container started.

The plan checks first. For each node it adds up what each live run there claims, subtracts the 4 GiB the host keeps for itself, and caps the result at what the node says is free now, less a 2 GiB margin when another run is there. A run that asks for more is blocked:

> run qwen holds 0.80 (96.9 GiB); at most 0.16 is left and this run asks 0.50

The preview draws a bar per node: each run, the host reserve, memory held outside any run, this run's claim and what is free. When the run does not fit, a button takes the largest fraction that does.

- A claim that cannot be read, because the node did not answer or reports no memory for the run, is **unknown**, never zero. An unknown neighbor turns the block into a warning.
- A run counts at the largest of its fraction, what the node measures it holding and what an earlier run of the same recipe and settings was seen holding.
- An engine that takes no fraction (picture and video servers) has no claim until it has run once. A recipe can state one. After that, plans use what was seen.
- The pre-flight also estimates whether the model's weights and cache fit inside the fraction you gave it. When they do not, it says by how much and offers the smallest fraction that holds them or the longest context that fits.

The check runs again right before the containers start, because a pull fills the page cache on a Spark. If the memory is still short, the node drops its caches and the launch waits up to 90 seconds. After that the run fails before anything was started, with the numbers and who holds the memory. **Settings → Runs** has **Check memory before a start** and **Longest wait for memory**.

## One node or several

The form is the same. Choose several nodes and the run is a gang of ranks: one container per rank, each started by its own node's agent.

Each node gives one GPU, so tensor parallel times pipeline parallel is the number of nodes. Choosing nodes sets the shape: two nodes give tensor parallel 2, four give 4. Typing a shape under **Automatic** chooses that many nodes. A shape that does not match the nodes is said under them, and **Deploy** stays off until it does.

Not every model can be shared by every number of nodes. vLLM and SGLang give each rank the same number of the model's attention heads, so a model with 32 heads splits over 2 or 4 nodes and not over 3. The pre-flight blocks such a run with **Model split** and offers a shape that works on the same nodes, such as tensor parallel 1 and pipeline parallel 3. A model whose `config.json` has not been downloaded yet cannot be checked this way.

![Three nodes and a model they cannot share evenly: the pre-flight blocks and offers another shape](../assets/screenshots/model-split.png)

Which engines can span nodes is in [Engines](engines.md#spanning-nodes). If the control node is kept off runs ([schedulable](nodes.md#schedulable) is off), Automatic picks peers.

## What a recipe serves

A recipe says what kind of API it starts: `chat` (the default), `embedding`, `image`, `video`, `speech`, `transcription`, `music` or `decision`. The run keeps that kind, and the Playground, the benchmarks and the curl command on the run's page follow it.

An engine serves only the kinds it claims. A recipe for a kind the chosen engine does not claim is refused at plan time with the reason.

| Kind | Served by |
|---|---|
| Chat | the language-model engines: vLLM, SGLang, llama.cpp and the others in the index |
| Embedding, transcription | vLLM |
| Pictures, video | `vllm-omni`, `sglang-diffusion` |
| Speech, music | `vllm-omni`; music also `ace-step` |
| Decision | `sglang/clef`, `laya` |

Image and video runs have no token metrics. Their page shows requests running, queued and finished.

## Reading a run

A run's name opens its page. It has the ranks, the engine's own metrics over the last 15 minutes to 30 days, the log and the event timeline. The header has **Copy the endpoint**, which is the run's OpenAI-compatible address, and a button that copies a ready-made `curl` for the kind the run serves. **Try it** opens the [Playground](playground.md) and **Benchmark** starts a [benchmark](benchmarks.md). [Monitoring](monitoring.md#what-an-engine-is-doing) says what the metrics are.

## Stopping and removing

- **Stop** ends the containers and keeps the record as history: which ports it held, which ranks came up, why it ended.
- **Remove** clears the record. It is a separate decision.

Both return at once. The badge reads *Stopping…* or *Deleting* until the nodes have caught up, and the buttons stay shut until then. Finished runs older than **Keep history for** in **Settings → General** (7 days by default) are removed by themselves. A rank that cannot be confirmed stopped is listed on the run's page with the node's ports it may still hold.

## Kubernetes

Under the preview, **Render manifests** shows what a cluster would be given for the same run: a `Deployment`, or a `LeaderWorkerSet` for a multi-node vLLM or SGLang run, a `Service`, and the Hugging Face cache as a claim or a host path. Nothing is applied. Below the YAML, **What the run does not say** lists what the manifests needed that the run does not carry, such as how many GPUs a rank uses. A multi-node llama.cpp run is refused.

## Mods

A recipe can name mods: a `run.sh` and its files, applied inside the container before the engine starts. A mod that would delete the filesystem, format a disk or reboot the machine is refused. One that reaches the network is allowed, flagged or refused as **Settings → Runs → Mods that download files** says. [Recipes](recipes.md#mods) says how to use one.
