---
title: Model transfer
description: How model bytes reach a node, from the Hub or from a peer, how each file is verified, and what limits the speed.
---

Model files reach a node in one of two ways: the node's agent downloads them from the Hugging Face Hub, or the node pulls them from another node that has them. In both the control plane decides what is wanted and the agent moves and verifies the bytes. What an operator sees, such as presence, replication and deleting, is in [Models](../guide/models.md).

## The pieces

| Piece | What it does | Where |
|---|---|---|
| Plan | The control plane holds the revision's manifest (per file, an `lfs_sha256` or a git sha1), narrows it by `allow_patterns` and sends the file list. The agent decides nothing about what a snapshot means. | `spark_pulse/tools/models.py` |
| Hub download | `DownloadSnapshot`: one plain HTTPS `GET resolve/<rev>/<path>` per file. The hash is computed while streaming, the file is kept as `blobs/<name>.incomplete` until it matches, is synced, and is then renamed. A restart resumes with `Range`, re-hashing the kept prefix. Cancel is read between chunks. Two files at a time (`NODE_PARALLEL_FILES`). | `agent/src/executor/download.rs` |
| Serve | `ServeSnapshot`: one ephemeral port on the source's listed fabric addresses. It requires mTLS against the cluster CA plus a ticket, an HMAC naming the destination, the source, the revision and the file list (ten minutes by default, fifteen at most). It is closed on `StopServe`, on expiry, or once the file set has been read. | `agent/src/executor/serve.rs`, `spark_pulse/tools/snapshot_ticket.py` |
| Pull | `DownloadSnapshot` with a `peer` source: the destination dials the source's addresses in order, fabric first, and checks that the certificate's SPIFFE id is the source node. It fetches each file as a Hub download does, so it verifies the same way. No Hub credential is sent to a peer. Eight files at a time (`PEER_PARALLEL_FILES`, the agent's cap). | `agent/src/executor/peer.rs` |
| Route | `models.replicate_via`. `auto` (the default) pulls through the two agents when both support it and otherwise uses rsync over SSH, saying so. `pull` uses the agents only. `rsync` is always SSH, over the address `node_service.transfer_route` picks. | `spark_pulse/tools/models.py` |
| Layout | Per-repository blobs only: a snapshot link never leaves the repository directory. | `spark_pulse/__init__.py` |

Every file is checked against the manifest, by sha256 where the Hub gives one and by git sha1 otherwise. A file that does not match is not kept. The agent hashes with `ring`.

## The Hub token stays on the Hub

The bearer token is sent only on the request to the Hub's `resolve/` URL. The download client follows redirects with reqwest's default policy, which drops `Authorization`, `Cookie` and `Proxy-Authorization` when the next URL differs in host, port or scheme, as the Hub's redirect to its CDN does. A test in `download.rs` (`the_token_does_not_follow_a_redirect_to_another_origin`) holds this.

## Layout and shared blobs

`huggingface_hub` can place blobs in a shared directory and link to them from each repository, and a link that leaves the repository directory cannot be copied or served on its own. The control plane sets `HF_HUB_DISABLE_SHARED_BLOBS=1` before it imports `huggingface_hub` (`spark_pulse/__init__.py`) and warns at startup if the library still reads it as false. The planner puts the same variable, and `HF_HOME`, in a run's environment (`backends/docker/planning.py`). A cache written earlier keeps its links, and the transfer follows them (`rsync --copy-unsafe-links`; serving and deleting follow links too).

## What limits the speed

Measured on two DGX Sparks joined by two 200 Gb/s ConnectX cables, moving `Qwen/Qwen3-14B` (18 files, 29.5 GB), once each way:

- **A Hub download is limited by the uplink.** Behind a 1 GbE port the agent's downloader, a Python stream, `curl` and `hf download` all landed within 2 percent of each other, so the agent does not need Xet. A faster uplink might change that, and none was measured.
- **A peer pull is limited by the destination's disk, not the fabric.** Durable writes (synced before the rename) converged on about 300 to 390 MB/s for rsync over SSH and for the pull alike, and a single file stream hashed at over 800 MB/s in memory. More streams help up to a point, which is why a peer pull runs eight files at a time.
- **The hash must not be the bottleneck.** The default `sha2` crate runs in software on aarch64 at about 250 MB/s per stream, so the agent uses `ring` (about 2 GB/s).

The pull is kept for what it needs rather than for speed: no SSH credential on the node, a ticket scoped to one revision and one file list, SPIFFE-pinned peers, `Range` resume, and the same per-file verification as a Hub download.

## Not measured

- A gated repository against the live Hub: no token was on either node. The redirect rule above comes from the code and its test.
- A Hub download at full speed on a fast uplink: the uplink on the test pair was 1 GbE.
- Resume deep into a 30 GB repository, and a pair of nodes other than the one used.
