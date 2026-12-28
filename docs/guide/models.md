---
title: Models
description: Download models, see which node holds a verified copy, copy them to other nodes, delete them and clear engine caches.
---

**Models**, under Library, is where the model files are. It lists every model on your nodes, downloads new ones, copies them between nodes and deletes them. The page has two more tabs: **Caches** has the caches engines fill, and **Sources** says where models come from.

## The catalogue

Anything in the Hugging Face hub cache (`$HF_HOME/hub`) is a model here, plus anything under a `local_path` source. A row shows the model, what it **serves** (chat, embedding, pictures and so on), its size on disk (the real size, not the sum of its links), its revision, its precision or quantization, and **Where**.

**Serves** comes from a recipe that runs the model, when there is one, and otherwise from the model's own files. A model whose files do not say shows a dash. The selector above the table filters by kind, and lists those as *Unknown*. Recipes also say which models a recipe refers to.

### Where a model is

| The row says | It means |
|---|---|
| **2 of 2 nodes** | every machine holds a verified copy |
| **spark-02 only** | one machine holds it and the others do not |
| **partial on spark-02** | a machine holds part of a snapshot. That is worse than none, because it deploys and then fails on a file nobody notices |
| **not checked** | the node did not answer, or was not asked. Its error is on hover |

The control plane asks each node for its file list through the node's agent and judges the answer itself, against the file list Hugging Face published for that revision. So *verified* means every file is there at the right size. *Partial* names what is missing, dangling or the wrong size. *Absent* means no snapshot.

A node that could not be asked is **unknown**, never absent. On a single machine the catalogue is the answer, and the column says so.

## Download a model

Press **Download model**. Give the model id (`org/model-name`), optionally a revision and a source, and start it. Downloads are tracked: queued, then running with progress and the current file, then done, failed or cancelled. **Cancel** stops one. A download started because a deploy needed the model says which run is waiting.

A model that needs a Hugging Face login uses the token from **Settings → General**.

**Where it runs** is **Download on**, under **Sources**:

- **Control plane** (the default) downloads on the control node and copies out.
- **Automatic** uses the control node when it has an agent and room for the model. Otherwise a run's first node, or the node with the most free disk that reaches the Hub, downloads for itself. On a multi-node run, every node that lacks the model downloads its own copy.
- A named node pins the download to that node. Nodes of a run that it is not among, and that lack the model, still download for themselves.

A node download goes through that node's agent file by file. Each file is hashed against the manifest as it lands, and a killed download resumes where it stopped.

## Copy to other nodes

A deploy copies by itself. When a run lands on a node without a verified copy of the model, the deploy copies it from the control node before any container starts. The run reads *Pulling*, and its timeline says what is going where. If a copy fails, the run ends in *Error* naming the node and the reason.

**Replicate** on a row makes the same copy ahead of time, to the nodes you pick. That is worth doing for a large model when you would rather not wait at deploy time. **Re-transfer even if already present** forces it.

The copy goes agent to agent over mutual TLS: the source node serves exactly the files of that revision on one short-lived port, and the other node pulls them, checks each against the manifest and resumes a cut transfer. No SSH is involved, so it works for a node that joined without it. Only then is the copy marked verified.

The bytes take the ConnectX fabric when a fabric configuration has been applied and verified, and the management network otherwise. On the pair it was measured on, that was 20 MB/s over Wi-Fi against 428 to 660 MB/s over the fabric, so a 22 GB model takes under a minute instead of fifteen. The result says which address was used.

**Copy between nodes**, under **Sources**, chooses the route:

- **Automatic** uses the agents, and falls back to rsync over SSH with a note for an agent that is too old.
- **Agents only** never falls back.
- **SSH (rsync)** always uses SSH.

Only what the control node holds verified is copied. Your Hugging Face token stays on the control plane, except that a node told to download from the Hub gets it for that job. Worker containers run with `HF_HUB_OFFLINE=1`, so a worker that is missing a file fails loudly instead of quietly downloading it.

## Delete a model

**Delete** asks which machines. A model on four Sparks is on four disks, and the dialog preselects the nodes that hold a copy, because a node without one has no disk to reclaim. Each node answers for itself: removed or not, how much it freed, or why it could not be asked. A node that refused is named.

Naming a revision leaves the files shared with other revisions alone. Naming none removes the repository.

## Models a recipe cuts down

Some engines read a model's large files once, at the first start, and write a file of their own from them. A recipe for such an engine can list the files a run still reads. After a run is ready, the control plane can delete the rest from the control node and the run's nodes, and the model then reads *verified* with a note that it is filtered.

It is **off by default**. **Delete files a run no longer reads**, under **Sources**, is the switch (*Allowed* or *Forbidden*). Forbidden deletes nothing, whatever a recipe says, because a recipe can arrive from a collection that updates itself. Deleting is refused when the patterns match no file, when the copy does not verify, or while another run that is not stopped reads the same model. The deploy preview warns before it happens. To get the whole model back, remove the file list from the recipe and download the model again without filters.

## Caches

The **Caches** tab lists, for each node, the directories an engine fills while it serves: the Hugging Face hub cache, vLLM's, FlashInfer's and Triton's, each with its path, size and file count. Each node is asked through its own agent, the control node included. A node that cannot be asked keeps its heading and says why.

**Clean** on a cache empties it on that node and leaves the directory. **Clean all on this node** empties every cache on that node except the models. Deleting downloaded weights is a different request and belongs to the **Catalogue** tab.

![The Caches tab of Models](../assets/screenshots/library-caches.png)

The **Storage** tab of a node's page has the same for that node alone, beside its disks.

![The Storage tab of a node](../assets/screenshots/node-storage.png)

## Sources

`/models#sources` holds:

- **Model sources**: where a model id is resolved from. The Hub, a mirror, or a local directory, each with an optional token.
- **Download on**, **Copy between nodes** and **Delete files a run no longer reads**, described above.

Each saves on its own.
