# Model transfer

How model bytes reach a node, and what that cost when measured on a real pair of Sparks (#276).

The design landed before the measurement: the agent downloads from the Hub itself (`DownloadSnapshot`, #287), serves a snapshot to one peer for one ticket (`ServeSnapshot`, #294) and pulls from a peer (`DownloadSnapshot` with a `peer` source, #313), writing self-contained repositories (#296). This page says what landed, what the numbers say about it, and the two things they say to change.

## What landed

| Piece | What it is | Where |
|---|---|---|
| Plan | The control plane holds the manifest (`trees/<rev>.json`, per-file `lfs_sha256` or git sha1), narrows it by `allow_patterns` and sends the file list. The agent decides nothing about what a snapshot means. | `spark_pulse/tools/models.py` |
| Hub download | One plain HTTPS `GET resolve/<rev>/<path>` per file through `reqwest` (rustls, HTTP/1), sha256 (or git sha1) computed while streaming, `blobs/<name>.incomplete` renamed after `fsync`, `Range` resume, cancel flag read between chunks. Two files at a time (`models.NODE_PARALLEL_FILES`). | `agent/src/executor/download.rs` |
| Serve | One ephemeral port on the listed fabric addresses, mTLS to the cluster CA plus an HMAC ticket naming destination, source, revision and file list. HTTP/1 with `Range`, closed on stop, expiry or once the file set has been read. | `agent/src/executor/serve.rs`, `spark_pulse/tools/snapshot_ticket.py` |
| Pull | `DownloadSnapshot.peer`: the destination dials the source's addresses in order (fabric first), checks the certificate's SPIFFE id, and fetches each file exactly as a Hub download does, so it verifies the same way. No credential is sent to a peer. Eight files at a time (`models.PEER_PARALLEL_FILES`, the agent's cap). | `agent/src/executor/peer.rs` |
| Route | `models.replicate_via`: `auto` (the default) pulls through the two agents when both can and falls back to rsync over SSH, saying so; `pull` is the agents only; `rsync` is always SSH, over the address `node_service.transfer_route` picks. | `spark_pulse/tools/models.py` |
| Layout | Per-repository blobs only; a snapshot link never leaves the repository directory. The control plane sets `HF_HUB_DISABLE_SHARED_BLOBS=1` before importing `huggingface_hub`. | `spark_pulse/__init__.py` |

## Setup

Two DGX Sparks (GB10, 20 cores, 121 GB), aarch64, ext4 on NVMe, joined by two 200 Gb/s ConnectX cables (a /24 per cable, MTU 9000). Each node's internet uplink is its 1 GbE port. Both ran their model containers throughout. Everything ran as the ordinary user inside a scratch directory, with a scratch `HF_HOME`; no token was present on either node, so the gated-repository case was not measured.

The repository is `Qwen/Qwen3-14B`: 18 files, 29,552,613,776 bytes, eight 3.8 to 4.0 GB safetensors shards, Xet-backed (`X-Xet-Hash` on every shard, the `resolve/` GET answers a 302 to `us.aws.cdn.hf.co/xet-bridge-us/…`).

Both nodes reach `huggingface.co` (200), `cas-server.xethub.hf.co` (404, reachable), `transfer.xethub.hf.co` (403, reachable), `us.aws.cdn.hf.co` (200) and `cdn-lfs-us-1.hf.co` (403, reachable) directly. A plain GET needs only `huggingface.co` and the CDN host it redirects to; `hf download` also needs the two Xet hosts.

## 1. Downloading onto a node

### Whole repository, link in a good state

One stream per tool, the link at about 80 MB/s, 29.55 GB:

| Tool | Wall | MB/s | CPU (user + sys) | Peak RSS |
|---|---|---|---|---|
| Python `requests` stream, sha256 on the fly, one file at a time | 384.9 s | 76.8 | 38.9 s + 22.4 s (15% of a core) | 33 MB |
| The landed Rust downloader (`download::run`, release musl build, `parallel_files = 1`) | 377.9 s | 78.2 | 166.5 s + 47.3 s (56%) | 4.5 MB |

The Rust path was run through a throwaway harness that builds a `DownloadSnapshot` from the Hub's file list and calls `download::run` with no token and no progress sink, so it is the landed code (agent 0.1.0 from `next`, #276), not a proxy. Both produced the same verified bytes (each checks every file against the Hub's sha256).

The Rust downloader used 3.5 times the CPU of the Python one for the same bytes. See [what to change](#what-to-change), item 1; the hashing library accounts for it.

`hf download` with Xet was not run to completion at full link speed: the uplink fell to a flat 7.9 MB/s partway through the session (below), and every later comparison ran at the link's ceiling.

### The link is the limit

Interleaved 90 s runs, three rounds in rotating order, wire bytes read from the NIC counter (`/sys/class/net/enP7s7/statistics/rx_bytes`), process killed at 90 s:

| Tool | Round 1 | Round 2 | Round 3 |
|---|---|---|---|
| `curl -L` piped through `tee` and `sha256sum` (one shard) | 7.92 | 7.91 | 7.89 |
| Python stream, 1 file at a time | 7.89 | 7.88 | 7.91 |
| Rust downloader, `parallel_files` 1 | 7.93 | 7.93 | 7.92 |
| Rust downloader, `parallel_files` 4 | 7.93 | 7.79 | 7.84 |
| `hf download` (Xet) | 22.3 wire, 7.5 on disk (674 MB) | 7.92 | 7.92 |

MB/s on the wire. Every tool lands within 1.5% of 7.9 MB/s, including four parallel files, except `hf` in round 1 (22.3 MB/s on the wire, but only 674 MB had reached disk in 90 s, about 7.5 MB/s: Xet reads ahead into memory): the uplink was shaped, not the tools. Outside this window the same uplink gave 77 to 100 MB/s (a single `curl` probe saw 100 MB/s; the full Rust and Python runs above 77 to 78; a Rust resume ran at 50.8 MB/s). That is a 1 GbE port, so 125 MB/s is the most any tool could ever have seen here. The one run that went faster than the rest, `hf` in round 1, moved 2,004 MB over the wire for 674 MB on disk: Xet fetches ahead into memory, and what has not been written when the process dies is gone.

**Reading.** On a 1 GbE uplink nothing here shows Xet beating the plain per-file GET through the Hub's LFS bridge, and the plain GET reached 62% to 80% of line rate on one stream. A faster uplink could change that; this one cannot.

### Resume after `kill -9`

Killed at 90 s into the repository, restarted, killed again after 60 s:

| Tool | On disk at kill | Wire during the 60 s resume | On disk after | Resumed from the kept bytes? |
|---|---|---|---|---|
| Python stream | 582.0 MB in one `.incomplete` | 456 MB | 1,021 MB (+439) | yes (`Range`, prefix re-hashed) |
| Rust downloader | 429.3 MB in one `.incomplete` | 3,045 MB | 3,364 MB (+2,935) | yes (`Range`, prefix re-hashed) |
| `hf download` | 459 MB across eight `.incomplete` | 472 MB | 660 MB (+201) | yes, from what had reached disk |

`hf` had fetched 2,228 MB in its first 90 s but only 459 MB was on disk; the rest, up to 1.7 GB, was in flight and lost. The two per-file tools lose at most one chunk. The resume is of a 29.5 GB repository killed early, not at 30 GB in; the link would not allow more, and the resume logic does not depend on position.

### Cancel

The landed downloader, `cancel` raised from a timer:

| Raised at | Returned | Result | Left behind |
|---|---|---|---|
| 1 s | 1.0 s | `DownloadCancelled`, "model-00001-of-00008.safetensors: the download was cancelled" | six small blobs landed; the shard as `.incomplete` |
| 40 s | 40.0 s | the same | shard `.incomplete` at 3,652,142,966 bytes |

Cancel takes effect within one chunk. Both runs landed in the first shard, so the between-files check is covered by the agent's own tests, not by this measurement. `hf download` has no cancel other than killing the process.

### Binary size

Static `aarch64-unknown-linux-musl`, the project's `release` profile (`opt-level = "z"`, LTO, strip):

| Build | Bytes |
|---|---|
| Before the HTTPS client (the commit before the reachability check, #321) | 3,948,032 |
| With `reqwest` (rustls, `rustls-no-provider`), #321 | 4,341,600 (+393,568, +10%) |
| `next` at this writing (everything landed since) | 5,390,912 |

The downloader's dependency is the HTTPS client, 0.39 MB. `hf-hub` with `hf-xet` was not built: nothing measured asks for it.

## 2. Moving a snapshot between the pair

Source `node-b`, destination `node-a`, the same 29,552,613,776 bytes, over the fabric. Each run starts with the destination directory removed and `sync`ed. "Cold" means the source files were dropped from the page cache with `posix_fadvise(POSIX_FADV_DONTNEED)` (works unprivileged on clean pages; `free` showed the cache fall and `vmstat` showed 285 to 950 MB/s of source disk reads). "Warm" means the files were just read end to end. The TLS pulls hash every file with sha256 as they land, as the agent does; neither run writes with `fsync`, so the last column adds the `sync` that follows to be comparable with the agent's `fsync` before rename.

| Transport | Source | Wall | MB/s into page cache | `sync` after | MB/s durable |
|---|---|---|---|---|---|
| rsync over SSH (`sshd` on a high port, user-level) | cold | 55.3 s | 533 | 40.4 s | 309 |
| rsync over SSH | warm | 46.5 s | 636 | 51.5 s | 302 |
| TLS, 1 stream (one file at a time) | cold | 44.4 s | 666 | 43.3 s | 337 |
| TLS, 1 stream | warm | 46.7 s | 633 | 47.4 s | 314 |
| TLS, 4 streams | cold | 43.2 s | 683 | 45.6 s | 333 |
| TLS, 4 streams | warm | 36.1 s | 818 | 40.8 s | 384 |
| TLS, 8 streams | cold | 36.2 s | 816 | 39.2 s | 392 |
| TLS, 8 streams | warm | 32.5 s | 910 | 45.5 s | 379 |

Over the other paths, one 3.84 GB shard through rsync over SSH, cold: the wired 1 GbE port 33.1 s, 115 MB/s; the Wi-Fi address 38.1 s, 100 MB/s; the second ConnectX cable warm, whole repository, 36.0 s, 810 MB/s (first run, no pre-`sync`).

CPU, from `vmstat` on each node during the runs: the destination averaged 12 to 27% of its 20 cores and the source 14 to 24% (that includes whatever the nodes were doing already); the client process alone used 70 to 117% of one core.

### What bounds it

The wire is not what limits a pull. Taking the disk out of the picture, with a 15.7 GB subset written to `/dev/shm` on the destination (warm source, one process per stream):

| Streams | TLS with sha256 | TLS, no hash | Plain TCP, no hash |
|---|---|---|---|
| 1 | 870 MB/s | 1,485 MB/s | |
| 4 | 2,738 MB/s | 4,516 MB/s | 7,982 MB/s |

The destination's disk is the limit. A 20 GiB `dd` of zeros wrote at 3.2 to 4.0 GB/s, which is not representative (the controller is not storing zeros); 20 GiB of incompressible data written and `fsync`ed ran at 663 MB/s, and the 18-file pulls drained at 300 to 390 MB/s once the page cache (24 GB at the default 20% dirty ratio) filled. So every durable figure above converges on one number, and the 800 to 900 MB/s figures are page cache. Per-file TLS on one stream matches rsync over SSH; more streams add 0 to 25% and then stop, because the writes are the bottleneck.

## Decisions

### Go: a pure-Rust downloader, no container fallback

Go, as landed (layer 1 of the research plan: per-file HTTPS `GET` with sha256 while streaming).

- It matches the Python client and `curl` at the link's speed, at 78.2 against 76.8 MB/s on a good link and within 1.5% of every other tool on a shaped one.
- It resumes and cancels as designed, in 4.5 MB of memory, for a 0.39 MB larger binary.
- Xet's advantage (parallel chunk fetch) is bounded by the uplink. On a 1 GbE port that bound is 125 MB/s, which one plain stream already reached 62% to 80% of. Layer 2 (`hf-hub`/`hf-xet` behind a feature) is not justified by anything measured; revisit it for nodes with a faster uplink.
- **The token stays on the Hub's host, settled from the code.** `download.rs` sends the bearer only on the request to the Hub's `resolve/` URL, with a client from `outbound::download_client` that uses reqwest's `Policy::limited(10)`: not a custom policy and not a manual redirect loop. reqwest 0.13's `remove_sensitive_headers` (`redirect.rs`) drops `Authorization`, `Cookie` and `Proxy-Authorization` whenever the next URL differs from the previous in host, port or scheme, which the Hub's 302 to `us.aws.cdn.hf.co` does. `the_token_does_not_follow_a_redirect_to_another_origin` (`download.rs`) pins it: a local front server that 302s to a second origin sees `Bearer …`, and the second origin sees no `Authorization` header. On the pair (#475), the agent's request for a gated repository the token is not granted came back 403 where the same request with no token is 401, so the token is sent and read; a public repository whose LFS files redirect to the CDN downloaded with the token attached, every file hash-checked. A gated download end to end still needs an account with one granted.
- The container `hf download` fallback stays documented and unbuilt. Nothing here failed the gate that would trigger it.

### Node to node: keep the mTLS per-file pull

Keep it as landed. On this fabric it is as fast as rsync over SSH (633 to 666 MB/s against 533 to 636 into cache, 314 to 337 against 302 to 309 durable), so the reasons to keep it are the ones the design started from: no SSH credential on the node, a ticket scoped to one revision and one file list, SPIFFE-pinned peers, `Range` resume, and the same per-file verification as a Hub download. The pair's disk, not the link, sets the time: about 90 s for 29.5 GB durable from the stand-in, 65.5 s for 30.9 GB with the landed pull at 8 streams (the table below).

For parallelism, `NODE_PARALLEL_FILES = 2` is right for the Hub (a shaped 1 GbE uplink gains nothing from more, and the Hub's rate limits count requests) and low for a peer pull on the fabric. Each cell is one run from the Python stand-in, not the landed pull. Four streams did best warm (384 against 379 MB/s durable at eight); eight beat four cold by about 18% (392 against 333). That is inside what one run per cell can resolve, so the number was settled with the landed pull instead.

**The landed pull, three runs per cell (#475).** `Qwen/Qwen3.8-27B-FP8`, 30,890,049,597 bytes in 81 files, the control node to the peer over the fabric, `sync` with `force` so every byte moves, verified on the node before publish; the stream count changed and the control plane restarted between runs, cells interleaved (2, 4, 8, 2, 4, 8, …). Wall time is the call's `duration_s`, durable (the agent `fsync`s before rename).

| Streams | Runs | Median | MB/s at the median |
|---|---|---|---|
| 2 | 90.6 s, 80.0 s, 105.4 s | 90.6 s | 341 |
| 4 | 103.8 s, 131.5 s, 94.0 s | 103.8 s | 298 |
| 8 | 76.9 s, 60.0 s, 65.5 s | 65.5 s | 472 |

Eight was the fastest in every round and its slowest run beat every run at 2 or 4, so `PEER_PARALLEL_FILES` is 8, the most the agent accepts (`download.rs`'s `MAX_PARALLEL`). The spread within a cell (up to 38 s at 4) is the destination's disk and page cache, not the wire. A slower destination disk could prefer fewer; nothing measured asks for a setting yet.

## What to change

1. **Hash blobs with `ring`, or the `asm` feature, not the default `sha2`.** The `sha2` 0.10 crate as the agent builds it runs in software on aarch64: 253 MB/s on this CPU. On the same 4 GB file: `ring::digest::SHA256` (already in the binary through rustls) 2,053 to 2,093 MB/s; `sha2` 0.10 with `features = ["asm"]` 1,788 MB/s (it builds in the `rust:alpine` musl container); `sha2` 0.11 943 MB/s; `sha256sum` 2.0 GB/s. The `ring` and default digests matched on the file, and `-C target-feature=+sha2` did nothing for 0.10. The software path is where the downloader's 166 s of user CPU went, and it caps each stream at 253 MB/s: two streams cannot exceed 506 MB/s, close to the disk's own limit, and the deep `ListSnapshot` verification of a 30 GB model costs two minutes of one core instead of fifteen seconds. Prefer `ring`: no new crate and no C compile step, so the x86_64 musl build is unchanged; `asm` is the smaller diff (one feature flag) at about 13% less speed. Landed (#466): `download.rs` and `snapshots.rs` hash with `ring`; `sha2` stays for the small things (identity, install, update, the ticket MAC).
2. **Raise the peer-pull parallelism above the Hub's 2**, as above. Landed (#466) as 4 streams (`models.PEER_PARALLEL_FILES`), raised to 8, the agent's cap, after the landed pull was repeated (#475, below); the Hub stays at 2.

Neither changes the protocol, the manifest or the layout. The page for [how nodes and the control plane talk](communication.md) already describes the pull as the default and rsync as the fallback.

## Shared blobs

`HF_HUB_DISABLE_SHARED_BLOBS`, checked on `huggingface_hub` 2.6.0 with `hf_xet` 1.8.2, on a small Xet-backed file (`sentence-transformers/all-MiniLM-L6-v2`):

| Variable | What the cache holds |
|---|---|
| unset | `hub/blobs/<prefix>/<xet hash>` is the file; the repository's `blobs/<sha256>` is a symlink `../../blobs/78/789f…` that leaves the repository directory, and so is the snapshot link behind it |
| `1` | `blobs/<sha256>` is the regular file inside the repository; only the snapshot link remains, and it points inside |

The control plane's own path is already set: importing `spark_pulse` puts `HF_HUB_DISABLE_SHARED_BLOBS=1` in the environment before `huggingface_hub` is imported (`spark_pulse/__init__.py`), `shared_blobs_warning()` reports it at startup if the library still reads it false, and the deploy's environment passes it to engines (`backends/docker/planning.py`). A cache written before that keeps its links, and the transfer's `--copy-unsafe-links` and the link-following serve and delete cover those.

## Commands

Everything ran as the ordinary user in a scratch directory, removed afterwards. Time, CPU and memory with `/usr/bin/time -v`.

```bash
# Download
python plaindl.py Qwen/Qwen3-14B dl-plain                       # requests stream + hashlib sha256, Range resume
./spike manifest.json "$PWD/dl-rust/hub/models--Qwen--Qwen3-14B" 1   # download::run; arg 4 raises cancel after N seconds
HF_HOME="$PWD/hfhome" hf download Qwen/Qwen3-14B                # huggingface_hub 2.6.0, hf_xet 1.8.2
curl -sL "$URL" | tee shard.bin | sha256sum                    # one shard
# manifest.json: curl -s 'https://huggingface.co/api/models/Qwen/Qwen3-14B?blobs=true'
# wire bytes: /sys/class/net/enP7s7/statistics/rx_bytes before and after; kill after N s with `timeout -s KILL N`

# Cold source cache (unprivileged)
python -c 'import os,glob; [os.posix_fadvise(os.open(f,os.O_RDONLY),0,0,os.POSIX_FADV_DONTNEED) for f in glob.glob("dl-plain/*")]'

# rsync over a user-level sshd (scratch port, key and host key)
sshd -D -e -f sshd.cfg &                                         # on the source; UsePAM no, AuthorizedKeysFile in the scratch dir
rsync -a --stats -e "ssh -i <scratch key> -p <scratch port> -o IdentitiesOnly=yes" "$USER@<peer fabric address>:<scratch>/dl-plain/" recv/

# TLS pull, one process per stream, files dealt out round-robin, sha256 on the fly
python tlsxfer2.py serve dl-plain <fabric address> <port> c.pem k.pem
python tlsxfer2.py pull recv/m <fabric address> <port> c.pem 4       # 1, 4 or 8; --nohash, --tls0, --files a,b

# Hash speed on the node
./shabench file sha2       # sha2 0.10 default: 253 MB/s; with the asm feature 1,788
./shabench file ring       # ring::digest: 2,053 to 2,093 MB/s
```

The Rust harnesses (a `DownloadSnapshot` built from the Hub's file list and passed to `download::run`, and a file hasher) were throwaway programs built in `rust:alpine` for `aarch64-unknown-linux-musl`, the container `scripts/build-agent.sh` uses, and are not part of the repository. The TLS pull in section 2's first table was a Python harness, not the landed pull: the landed one needs a cluster CA, a node certificate and a minted ticket, which a throwaway cannot stand in for. The Python pull uses OpenSSL where the agent uses rustls with `ring`; both are AES-GCM on the ARMv8 crypto extensions, so the wire numbers carry over, and the disk limit is the same code path either way.

## Not measured

- A gated repository against the live Hub: no token was on either node. The redirect behaviour is answered from the code and a unit test instead (above).
- `hf download` over the whole repository at full link speed: the uplink was shaped when it ran.
- Resume at 30 GB depth; the kill came early in the repository.
- The landed pull at one stream, or on any pair but this one: it was measured at 2, 4 and 8 streams (#475, above).
