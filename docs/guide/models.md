# Models and replication

The **Models** page of Library (`/models`): the catalogue, with the caches that
fill the same disk as a section under it — `/cache` is still an address, and it
opens here — and **Sources** (`/models#sources`), where the model sources are
edited.

## The catalogue

Anything in the Hugging Face hub cache (`$HF_HOME/hub`) is a model here, plus anything under a configured `local_path` source. Recipes are consulted only to say which of them reference a given model.

Each entry carries what the config file says — precision, quantization method, context length — and its size on disk, counted through the symlinks so a snapshot reports what it actually occupies rather than the sum of its links.

## Downloading

Downloads are tracked jobs: queued, running with progress and current file, then completed, failed or cancelled. A download started because a deploy needed the model says which deployment is waiting on it, so a progress bar on a page you navigated away from is not an orphan.

**Where it runs** is **Download on** (`models.download_on`, in Sources). *Control plane* (the default) downloads on the control node and replicates outwards. *Automatic* uses the control node when it has an agent and room for the model; otherwise a run's rank-zero node, or the schedulable node with the most free disk that reaches the Hub, downloads for itself, and on a multi-node run every node that lacks the model does. `node:<id>` pins one node (a bare id is refused); the dropdown lists the registered nodes and writes that form for you. A node download goes through that node's agent, file by file, each hashed against the manifest as it lands and resumed where a killed download stopped, and the control plane judges the result from the node's own listing.

## Presence: verified, partial, absent

"Is the model on that node" has three answers, and the middle one is the point.

```mermaid
flowchart LR
  A["Ask the node<br/>ListSnapshot"] --> B["Files, sizes,<br/>symlink? resolves?"]
  B --> C{"Compare against<br/>the manifest we hold"}
  C -->|"every file, every size"| V["verified"]
  C -->|"missing · dangling · wrong size"| P["partial<br/>and it names what"]
  C -->|"no snapshot"| Z["absent"]
  A -.->|"no answer"| U["unknown<br/>— not absent"]
```

The check that this replaced ran `test -d …/snapshots` and called a hit *present*. That directory exists after a transfer that copied no symlinks, after one that copied symlinks but no blobs, and after one that truncated every file — so *present* meant nothing.

Now the node lists its snapshot through its agent and the verdict is reached on the control plane, against the manifest the hub published for that revision. A snapshot copied without its blobs is a directory of links that lead nowhere, and it is reported as exactly that.

`deep` additionally compares hashes. It is opt-in because it reads every byte: sizes alone already catch every truncation this stack produces.

## Replicating to other nodes

**A deploy replicates for itself.** When a run lands on a node other than the control node, the deploy asks that node whether it holds a verified copy of the model, and of each repository the recipe's `downloads` names, and copies what is missing from the control node before any container is created. You press Deploy and nothing else. The run reads *Pulling* while the bytes move, its timeline says which repository is going to which node and when it landed, and the request has already returned. A copy that fails ends the run in *error*, naming the repository, the node and the reason, with nothing started; stopping or removing the run while it copies starts nothing either, though a transfer already under way is left to finish as a copy of the model on that node.

Three limits. Only what the control node holds verified is copied: a repository that is on every node of the run and not on the control node is already present and is left alone. A node that could not be asked does not hold the deploy back: the run carries a warning and starts as it would have before. And an engine whose workers serve over RPC (llama.cpp) loads the model on rank zero only, so only that node is sent it.

**Replicate** on the Models page (`POST /api/models/{id}/sync`) makes the same copy ahead of time, which is worth doing for a large model when you would rather not wait for it at deploy time. How the bytes travel is the same either way:

Replication goes through the agents when both support it. The control plane mints a ticket naming the two nodes, the revision and the files, and the control node's agent serves exactly those files on one short-lived port, fabric addresses first. The node's agent dials it over mutual TLS (the certificate must chain to the cluster CA and name the source node), pulls eight files at a time, checks every file against the manifest as it lands and resumes a partial file. A transfer cut short by a network blip carries on from what already landed. The node's own listing is then verified here, and the result says `transfer_via: pull` with the address it used. No SSH is involved, so this works for a node that joined without it.

**Copy between nodes** (`models.replicate_via`, in Sources) chooses: *Automatic* (the default) uses the agents and falls back to rsync over SSH, with a warning on the result, for an agent that predates the capability; *Agents only* never falls back; *SSH (rsync)* always uses SSH.

The rsync route copies the whole cache entry — blobs, snapshots, refs and trees — with symlinks intact, resumable, uncompressed. All four directories travel together or none of them do: copy the snapshot without the blobs and every link dangles; copy the blobs without the manifest and nothing can ever prove the copy is complete.

**The bytes take the fabric, not the management NIC.** A node is reached at the address it is registered at, and on a Spark that is very often Wi-Fi: measured on a real pair, 20 MB/s there against 428–660 MB/s over the ConnectX fabric — fifteen minutes for a 22 GB model, or under one. So once a fabric apply has come back verified, the node's fabric addresses are on its registry record. The agents' pull dials them first; an rsync transfer prefers whichever of them answers on the SSH port right now, falling back to the registered address when none does. Slow beats failed, and the result says which address was used and why, so a transfer that crawls tells you it is on the management link rather than leaving you to infer it from the rate. Nothing else moves: the agent stream, every command, and every event still name the node's registered address.

After the transfer the node's copy is verified against the manifest, and only then renamed into place. A verified replica gets a completion marker recording the revision, the byte count and when it was proven.

Your Hugging Face token never leaves the control plane, except to a node told to download from the Hub, which is handed it for that job and keeps it out of every log line, progress frame and error. Worker containers are handed `HF_HUB_OFFLINE=1`, so a worker missing a file fails loudly instead of quietly re-downloading it over the uplink from every node at once.

## A model narrowed after its first start

**A recipe can have the control plane delete most of a model.** A v2 recipe's `keep_after_start` lists the files of its model a run still reads once it has started; after a run of that recipe has become ready, every other file of the model is deleted from the control node and from the run's nodes. The whole model has to be downloaded again if those files are ever needed.

```yaml
keep_after_start:
  - "*.json"
  - "*.jinja"
  - model-00043-of-00043.safetensors
```

A copy narrowed this way is recorded as a filtered download is: its marker names the patterns for the revision, presence reads **verified** (filtered) here and on the nodes, replication ships exactly the kept files, and a deploy still finds the model present. It is the same state a download with patterns leaves, reached by deleting instead of by not fetching. Deleting the same files by hand does not do this: the copy then reads *partial* for good.

A copy is judged by the files on disk against the revision's file list, not by its marker alone. A copy that holds every file is whole even when an earlier one-file download left a marker naming less, and it is narrowed as a whole copy. An older download kept no file list inside the copy; the one the control plane stored for the same revision is used, and is written into the copy when it is narrowed. With no file list anywhere, nothing is deleted.

What is removed, exactly:

- only files of one revision, the one the control node's copy is at (`refs/main`), and only those the revision's manifest lists and no pattern matches;
- a file's bytes only when no other revision of the model on that machine still links them;
- never another revision, another model, or a repository the recipe's `downloads` names.

Nothing is removed when the patterns match no file, when a copy does not verify, or while another deployment that is not stopped reads the model (as its model or a repository its recipe names) or a download of it is running. A deletion that a node stopped half way is finished by the next ready run, and a run of another recipe is refused on a copy cut down for this one. A node's copy is narrowed in place by the node's own agent, which is sent the exact files to keep; nothing is copied, and another revision of the model on that node keeps every file and every byte it uses. A node whose agent is older than the control plane is skipped with a warning that says to update it. A model held only on the nodes is narrowed there by the file list kept when it was downloaded.

*Delete files a run no longer reads* in Sources (`models.narrow_after_start`) is off by default: until it is turned on, no recipe deletes anything. [Deploying](deploying.md#files-a-run-stops-reading-after-its-first-start) has the rules in full.

To get the whole model back, take `keep_after_start` out of the recipe and download the model again without patterns. That download makes the control node's copy whole and drops the filter; the next deploy then copies the whole model to the run's nodes. With the key still in the recipe, the next ready run narrows it again. A node whose copy was left alone because it was *partial* can be settled by deleting the model from that node: the next deploy sends it the narrowed copy.

## Where a model is, on the row

The table answers "can I delete this" before the dialog is opened. One column, four verdicts, from the presence check above:

| the row says | it means |
|---|---|
| **2 of 2 nodes** | every machine holds a verified copy |
| **spark-b only** | one machine holds it; the others do not |
| **partial on spark-b** | a machine holds part of a snapshot — worse than none, because it deploys and then fails on a shard nobody notices |
| **not checked** | nobody answered, or nobody was asked; the node's own error is on hover |

A node that could not be reached is never counted as a node without a copy. On a single-machine install the catalogue *is* the answer, and the column says so rather than leaving you to wonder whether it was asked.

## Deleting

Deleting asks which machines. A model replicated to four Sparks is on four disks, and the dialog preselects the nodes presence says hold a copy — a node without one has no disk to reclaim. Every node answers for itself: removed or not, how much it freed, or why it could not be asked, and a node that refused is named rather than folded into "deleted".

Naming a revision leaves the shared blobs alone, because they belong to the revisions that stay. Naming none takes the repository.

## Caches, per node

Under the catalogue: the four directories an engine fills while it serves — the Hugging Face hub cache, vLLM's, FlashInfer's JIT cache and Triton's — **one sub-section per node**, each with its own total, its own cards and its own buttons.

They were single-node until 1.29. The control plane walked its own `~/.cache` and the page presented the answer as the cluster's, so on a two-node install the section described one machine and did not say which. Every node is now asked through its own agent (`ScanCache`), the control node over loopback exactly as a peer is. What the control plane owns is the *definitions* — which directories are caches, what they are called; what only the node knows is where its `$HOME` is, so the paths travel as `~/…` and each node expands them against its own. The card shows the path that node resolved.

A node that could not be asked keeps its heading and says why — an agent too old to know the operation says so, and the remedy is to update it. Unknown is not empty: a section quietly showing four zeroes would report a full disk as free.

Emptying is per node, and never removes a directory — only what is in it, because a cache directory that vanishes is one Docker recreates owned by root. **Clean all on this node** sweeps every cache on that machine *except the models*: deleting 48 GB of downloaded weights is a different request from freeing some JIT artefacts, and it belongs to the Models section above, which knows which nodes hold a copy. The agent enforces that itself — it refuses the hub cache unless the request explicitly names it, refuses any path outside the agent user's home, and unlinks a symlink rather than following it out.

## Sources

`/models#sources` holds where a model id is resolved from (the Hub, a mirror, a `local_path` directory, each with an optional token), **Download on** and **Copy between nodes**. It saves on its own. The download form offers the list of sources; it does not own it.
