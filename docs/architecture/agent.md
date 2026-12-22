# The node agent

One static Rust binary per node. It dials the control plane, holds a mutually-authenticated gRPC stream open, and executes what arrives on it.

For the ports, the stream and how HA changes it, see [How nodes and the control plane talk](communication.md).

## Why the agent dials out

```mermaid
flowchart LR
  subgraph Node
    A["spark-pulse-agent"]
  end
  subgraph "Control plane"
    H["agent hub<br/>one inbound port"]
  end
  A -->|"Session() — the agent connects"| H
  H -->|"commands, on that stream"| A
  A -->|"heartbeats, results, progress"| H
```

Three things fall out of that direction. The control plane listens on **one** port for a cluster of any size. Identity is authenticated **once per connection** instead of once per operation. And heartbeat liveness and command-channel liveness become the **same fact** — a node that can be commanded is by definition a node whose stream is up.

## The load-bearing rule of the protocol

**Command outcomes travel as payload, never as a gRPC status.**

Every operation answers with a `CommandResult` whose outcome is either a typed success or a `CommandFailure`.

- A result that arrives means the node was reachable and the outcome is **definite**.
- No result means **unreachable, and the outcome is unknown**.

A gracefully shutting-down gRPC server also returns `UNAVAILABLE`, so a status code cannot carry that distinction and is never asked to. This is the same three-state honesty the UI shows: *verified*, *partial* and **unknown** are different answers, and only the first two are grounds to act.

## Fencing

Every command carries an epoch — the controller's term, persisted in the database (`meta`, `control.term`) and strictly increased in one transaction at every control-plane start (`agent/control_state.py`). The agent refuses any command carrying an epoch lower than the highest it has seen. Fencing happens **at the resource**, by the process that owns the Docker daemon, so a command from a control plane that has since been replaced cannot act even if it is still in flight. With one control plane there is no leader election to be on the wrong side of; with several replicas the lease's term is the epoch (see [Control-plane topologies and HA](control-plane-ha.md)).

The highest epoch an agent has seen is kept in an `epoch` file beside its identity (0600, written atomically and made durable *before* the agent acts on it), so a restart does not forget it. Once any non-zero epoch is known, a command carrying epoch 0 is refused as well, and a `Welcome` carrying an older epoch ends the session: the agent logs `welcome epoch N older than stored M`, keeps its mark and redials at its slowest backoff. The agent also sends its stored mark as `Hello.known_epoch`; a control plane whose own term is lower does not refuse a node the ledger has accepted: it raises its term to `max(stored, known_epoch) + 1`, logs it, and the node attaches on that `Welcome` (a fresh or restored database converges). Authorisation refuses a node that is not accepted before its `known_epoch` is read, so no such node is ever a floor (the servicer keeps a defensive refusal after that check, unreachable while authorisation holds); each node may raise the term once per process (a repeat is refused, so repeated dials do not ratchet it), and a jump larger than 2^32 is refused with `FAILED_PRECONDITION` and logged (one error per node per process, no flapping, nothing queued) and says to run `spark-pulse-agent --reset-epoch` on the node. `--reset-epoch` removes the file and writes an `epoch.reset` marker; a running agent re-reads the file before each dial and lowers its in-memory mark only when that marker exists (then deletes it), so it reconnects on its next attempt without a restart. A file that vanished without the marker is treated as damage: the agent keeps its mark, writes it back and logs an error. The file is written under a lock and never to a value not above the stored one. A `Cancel` carries the controller's epoch and is fenced like a command (epoch 0 is not fenced: a cancel only stops work), so a superseded control plane cannot cancel work either. If the agent cannot write a new epoch to disk it keeps the session (heartbeats flow, the node stays visible) and refuses any command carrying the new epoch with `EpochPersistError` until the write works; the error is logged naming the directory. A configuration error an operator must fix by hand (an `epoch` file that exists but does not parse, a missing `--control`) exits with status 2, which the unit's `RestartPreventExitStatus` keeps systemd from retrying. That is the recovery for a control plane restored from older state. If the file exists but does not parse the agent refuses to start with status 2 and names it (an I/O error exits 1, so systemd retries), rather than treating it as 0; run `spark-pulse-agent --reset-epoch --dir <identity dir>` (it removes the file, leaves the marker, and touches nothing else) to accept that the node has seen no epoch. A missing file is 0, and a new identity starts again from 0.

An agent holds a **list of control endpoints**, not one address (#281): the operator's `--control` targets, re-read at every start, plus the *learned* ones, which are all that `control_endpoints` in `identity.json` holds. `--control` and `--enroll-target` take a comma-separated list; a changed `--control` is the authoritative seed. Dial order is a pending hinted leader, the last endpoint that welcomed the node, the operator's targets, then the learned ones, with the existing jittered backoff. The operator's own `--control` targets are never dropped; the rest is learned, and each mTLS-verified `Welcome` replaces the learned part with the address that sent it plus `Welcome.endpoints` (validated, capped at 32), so a retired replica stops being dialled (a `Welcome` that advertises nothing keeps the learned list and only adds its sender). More than two `NotLeader` hints in a row without a `Welcome` back off instead of being followed promptly. An enrolment call that ends in DEADLINE_EXCEEDED, CANCELLED or UNKNOWN may have been acted on, so the same target is asked once more and then the transport error is reported; `not the leader` moves straight on, and an UNAVAILABLE the server marked with the `x-spark-pulse-refunded` trailer (it failed after redeeming and gave the token back) is asked once more on the same target and then moves on; an unmarked UNAVAILABLE after the request went out is treated like the uncertain statuses (same target once, never another); INTERNAL is final. A `--control` or `--enroll-target` with nothing usable in it exits 2 naming the value. A session that had been welcomed and then drops restarts from the last good address; only a dial or handshake that never got a `Welcome` moves on, and a hint that names nothing to dial counts as such a failure (backoff applies). A standby answers the first frame of a session with `NotLeader{leader, endpoints, term}` and closes; the agent dials the hinted leader, never persists a hint until a `Welcome` from that address succeeds, and drops a hint whose term is older than the epoch it holds. `Enroll` and `Renew` against a standby are refused with `FAILED_PRECONDITION` `not the leader` and the hint in trailing metadata (`x-spark-pulse-leader`, `-endpoints`, `-term`); the enrolment loop moves to its next target, the token unspent. A single control plane (the default) never sends `NotLeader`; a standby does, through `ControlPlaneServer(leader_check=...)`, which the lease supplies.

The cluster id is not stored: it is derived from the cluster CA's public key (the first 16 bytes of the SHA-256 over the SubjectPublicKeyInfo of the first certificate of the bundle, the CA the control plane signs with, formatted as a UUID; an authority added for a rotation does not change it; `identity.cluster_id_of`). It survives a database reset or restore because the CA does, and it changes exactly when the CA changes, which already forces every node to re-enrol. An agent keeps the id it was told in `identity.json` (`cluster_confirmed`, set at enrolment, where the id is the digest of the CA the pin just checked): the agent recomputes the id from its own pinned CA and confirms an id only when it equals that digest, at enrolment or from the first `Welcome` whose epoch it accepts after an upgrade (an older control plane's per-start uuid is accepted for the session and never pinned), and from then on a `Welcome` naming another cluster is refused, logged, and the agent redials at its slowest backoff. There is no protocol change for that refusal, so the control plane sees the session attach and then drop (a short connected-to-disconnected flap, once per slow redial) until the node is re-enrolled. With several replicas the lease's term becomes the source of the epoch behind the same function ([the HA record](control-plane-ha.md), #284). A damaged `control.term` row is an error, never a reset to zero: the app still starts with the agent layer disabled, the log and `GET /api/config` (`agent_layer.error`) say why, and the operator repairs the row or runs `spark-pulse-agent --reset-epoch` on the nodes. The hub never sends epoch 0.

## What it can be asked

Container operations — the set a `DockerService` publishes, so the two implementations are signature-identical:

```
run_container · ensure_directories · stop_container · get_container_status
exec_in_container · copy_to_container · copy_dir_to_container · get_logs
list_managed_containers · get_container_by_deployment · get_container_by_recipe
image_exists · image_info · list_images · pull_image · remove_image
probe_serve_process
```

`ProbeServeProcess` says whether a run's engine process is still in its container, from the daemon's process table, so it needs the daemon like the rest of this set.

And what the *machine* answers, which has no Docker equivalent:

| Command | Answers |
|---|---|
| `GetFacts` | What the node **is** — GPU count, memory size, kernel, platform, container runtime. The same facts ride every `Hello` and heartbeat. |
| `GetNodeStats` | What it is **doing** — utilisation, temperature, free memory, disks, GPU processes, memory pressure (PSI) and reclaim counters. GPUs are read through NVML by the helper's unprivileged `gpu-sensor` child when it is there, and `nvidia-smi` otherwise. An `include` list of sections limits what is read. |
| `CheckNode` | The pre-flight's node-local checks — runtime, GPU, memory, memory shape, ports, interfaces, disk — read **and judged** on the node, one typed finding per check. |
| `Diagnose` | The doctor's reads — unit, linger, Docker socket, disk, clock, sudoers, fabric and its counters, engine-cache ownership, the node clean-ups — as typed readings, `light` or `full` tier. |
| `ListSnapshot`, `RemoveSnapshot` | The files of one model snapshot (path, resolved size, symlink, does it resolve, optionally sha256); delete a revision or a repository. |
| `PruneSnapshot` | Cut one revision down to the files the control plane names, for a recipe's `keep_after_start`: refuse with nothing changed unless every kept path is in the snapshot, write the completion marker, unlink the revision's other entries, then remove the blobs no revision's snapshot links. A link is unlinked, never followed; a repository that is a link in the hub is pruned where it really is. An agent lists `prune_snapshot` in its capabilities when it answers this. |
| `RunNative`, `StopNative`, `GetNativeStatus`, `GetNativeLogs`, `ListNative` | A Mac's runs: an installed engine as a sandboxed launchd job, with the container operations' answers. macOS only, reported as the `native_runs` capability. |
| `FetchArtifact`, `GetArtifact` | An engine that is an archive, for those runs: fetched over https, refused unless it hashes to the index's sha256, unpacked once per digest; whether it is here and where its program is. macOS only, reported as the `engine_artifacts` capability. |
| `DownloadSnapshot` | Fetch a snapshot file by file from the Hub, or from a peer's listener, hashing each against the manifest the control plane sent. |
| `ServeSnapshot`, `StopServe` | Serve one snapshot to one peer over mTLS, for one ticket. See [Model transfer](model-transfer.md). |
| `ScanCache`, `CleanCache` | Measure and empty the engine caches under the agent user's home. |
| `CompactMemory` | Drop the page cache and compact memory — through the helper's `WriteKernelKnobs` when its `actions` unit runs, else `sudo -n tee` on two fixed paths — answering with the buddy lists before and after. |
| `TerminateProcess` | Signal one process. For the stray holding VRAM that no deployment claims. |
| `ConfigureFabric` | Bring up the ConnectX connections with `nmcli` and read them back. |
| `ProbeOutbound` | Whether the node reaches the Hub and the image registries. Only when asked. |
| `InvokeHelper`, `GetHelperStatus` | Relay one request to a root helper unit; ask each unit `Hello`. |
| `GetHostEvents` | The node's event ring (helper events, GPU Xid errors, memory stalls) after a cursor. |
| `InstallBundle` | Update this agent from a bundle, over the stream. |

Op 33 was `RunHostProbe`, a shell line the control plane chose and the agent ran. It is gone (`reserved` in the proto): nothing sends a node a command line to run. The agent reads `/proc`, `/sys`, `statvfs` and its own daemon, and execs the few programs it needs by argv, never through a shell (`agent/src/executor/checks/`). The control plane sends what a check needs and the policy a verdict depends on, and puts each `reason_code` into the operator's language.

An agent older than an op answers `command carries no op`, which the control plane reads as *needs an update*, never as a failed check.

Everything in the table above is answered even when Docker is down; the container operations, `ProbeServeProcess` included, are not — a node whose daemon has died is exactly when an operator wants to see its GPU, its free space and what the doctor says.

## The helper, relayed

The agent is a static musl binary and runs as the operator. NVML (a glibc library) and anything that needs root live in a second binary, `spark-pulse-helper`, run as two socket-activated root units. The agent is a **dumb relay** to them: `InvokeHelper` carries an encoded request it never decodes, so a new helper action needs no agent release. The control plane picks the unit from the action's declaration, and the helper checks the caller's uid before reading a byte. See [The helper](../reference/helper.md).

## Installing and updating itself

The agent installs itself; there is no install script. `spark-pulse-agent install` lays the release out, writes the user unit, installs the sudoers drop-ins it is asked for (each checked with `visudo -cf` first), enrols and starts the unit, and `--dry-run --json` reports every step without taking it. The SSH bootstrap uploads the binary and runs that same command; a join without SSH runs it as `install --join` ([communication](communication.md#joining-without-ssh)). `install-helper` installs the helper's root units from the bundle, re-running itself under `sudo`. `uninstall` removes what `install` wrote and keeps the identity unless asked. `render` prints the unit or a sudoers drop-in, for the doctor to compare.

An update travels on the stream, not SSH: `InstallBundle` unpacks the bundle beside the running release, checks the new binary answers `--version`, repoints `current`, replies, and then restarts its unit. A helper in the bundle is staged into the helper's staging directory for the helper's own `UpdateHelper` action, which checks it before root runs it; the agent never starts or installs a helper by itself. The control node's agent is a child of the control-plane process and updates with the package.

## Two rules the agent's own code follows

**Nothing that reads the machine may fail.** A node without `nvidia-smi` still answers, with an empty GPU list and a line in `unavailable` saying why. A panel showing nothing is a worse answer than one saying what it could not read.

**An absent measurement stays absent.** A DGX Spark reports `[N/A]` for GPU memory because the pool is unified. Every measurement is `optional` in the protocol, so absence is representable and never becomes a zero.

## Deciding stays on the control plane

`ListSnapshot` returns names and sizes and **no verdict**. Whether a listing means *verified*, *partial* or *absent* is decided by `hub_cache` against the manifest the control plane already holds.

The arrangement this replaced shipped `hub_cache.py` to each node over SSH and ran it there — a second copy of the verifier on a machine that may not have the interpreter for it. Re-implementing the verifier in Rust would have been a third. A directory listing cannot disagree with itself.
