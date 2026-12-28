---
title: The node agent
description: What the agent is, why it dials the control plane, the rule its protocol keeps, what it can be asked, and how it fences stale commands and updates itself.
---

The agent is one static Rust binary per node. It dials the control plane, holds a mutually authenticated gRPC stream open, and executes what arrives on it. Ports, enrollment and HA are in [How nodes and the control plane talk](communication.md). What an agent reads and runs on a node is listed in [what it uses](../guide/nodes.md#what-it-uses).

## Why the agent dials out

```mermaid
flowchart TD
  A["agent<br/>on the node"] -->|"opens Session()"| H["agent hub<br/>one inbound port"]
  H -->|"commands, on that stream"| A
  A -->|"heartbeats, results, progress"| H
```

The control plane listens on one port for a cluster of any size. Identity is checked once per connection, not once per operation. Heartbeat liveness and command-channel liveness are the same fact: a node that can be commanded is a node whose stream is up.

## Outcomes travel as payload

Every operation answers with a `CommandResult` that holds a typed success or a `CommandFailure`.

- A result that arrives means the node was reachable, and the outcome is **definite**.
- No result means **unreachable, and the outcome is unknown**.

A gRPC status cannot carry that distinction, because a server that is shutting down gracefully also returns `UNAVAILABLE`. So no outcome is ever a status. The same three answers show in the app: *verified*, *partial* and *unknown* are different, and only the first two are grounds to act.

## What it can be asked

Container and image operations, the same set the Docker service publishes: `RunContainer`, `EnsureDirectories`, `StopContainer`, `GetContainerStatus`, `ExecInContainer`, `CopyToContainer`, `CopyDirToContainer`, `GetLogs`, `ListManagedContainers`, `GetContainerByDeployment`, `GetContainerByRecipe`, `ImageExists`, `ImageInfo`, `ListImages`, `PullImage`, `RemoveImage`, and `ProbeServeProcess` (whether a run's engine is still in its container, from the daemon's process table).

What the machine answers, which has no Docker equivalent:

| Command | Answers |
|---|---|
| `GetFacts` | What the node is: GPU count, memory, kernel, platform, container runtime. The same facts ride every `Hello` and heartbeat. |
| `GetNodeStats` | What it is doing: utilization, temperature, free memory, disks, GPU processes, memory pressure and reclaim counters. GPUs are read by the helper's unprivileged `gpu-sensor` when it is there, and `nvidia-smi` otherwise. |
| `CheckNode` | The pre-flight's node-local checks, read and judged on the node: one typed finding per check. |
| `Diagnose` | The doctor's reads (unit, linger, Docker socket, disk, clock, sudoers, fabric, cache ownership, clean-ups) as typed readings, `light` or `full`. |
| `ListSnapshot`, `RemoveSnapshot`, `PruneSnapshot` | The files of one model snapshot; delete a revision or a repository; cut a revision down to the files a recipe's `keep_after_start` names. |
| `DownloadSnapshot`, `ServeSnapshot`, `StopServe` | Fetch a snapshot file by file from the Hub or a peer, hashing each file against the manifest; serve one to one peer for one ticket ([Model transfer](model-transfer.md)). |
| `ScanCache`, `CleanCache` | Measure and empty the engine caches under the agent user's home. |
| `CompactMemory` | Drop the page cache and compact memory, through the helper's `WriteKernelKnobs` when the `actions` unit runs, else `sudo -n tee` on two fixed paths. |
| `TerminateProcess` | Signal one process, for a stray holding GPU memory that no run claims. |
| `ConfigureFabric` | Bring up the ConnectX connections with `nmcli` and read them back. |
| `ProbeOutbound` | Whether the node reaches the Hub and the image registries. Only when asked. |
| `InvokeHelper`, `GetHelperStatus` | Relay one request to a root helper unit; ask each unit `Hello`. |
| `GetHostEvents` | The node's event ring (helper events, GPU Xid errors, memory stalls) after a cursor. |
| `InstallBundle` | Update this agent from a bundle, over the stream. |
| `RunNative`, `StopNative`, `GetNativeStatus`, `GetNativeLogs`, `ListNative` | A Mac's runs: an installed engine as a sandboxed launchd job. macOS only (`native_runs`). |
| `FetchArtifact`, `GetArtifact` | An engine that is an archive, for those runs: fetched over HTTPS, refused unless it hashes to the index's sha256, unpacked once per digest. macOS only (`engine_artifacts`). |

No operation is a command line. The agent reads `/proc`, `/sys`, `statvfs` and its own daemon, and runs the few programs it needs by argv, never through a shell (`agent/src/executor/checks/`). The control plane sends what a check needs and the policy a verdict depends on, and puts each `reason_code` into the operator's language.

An agent older than an operation answers `command carries no op`. The control plane reads that as *needs an update*, never as a failed check. Everything above except the container operations is answered while Docker is down, because a node whose daemon has died is when an operator most wants its GPU, its free space and the doctor's findings.

## Fencing

Every command and cancel carries an epoch, the control plane's term. The agent refuses one below the highest it has seen, so a control plane that has been replaced cannot act, even with a command still in flight. The fence is at the resource, in the process that owns the Docker daemon.

- The highest epoch seen is kept in an `epoch` file beside the identity (0600), written and made durable before the agent acts on it. A restart does not forget it.
- Once a non-zero epoch is known, epoch 0 is refused, and a `Welcome` with an older epoch ends the session. The agent redials at its slowest back-off.
- The agent reports its mark as `Hello.known_epoch`. A control plane whose own term is lower raises it above the mark of a node it accepts. A node it does not accept is never a floor.
- If the agent cannot write a new epoch, it keeps the session and refuses commands that carry it until the write works.
- A cluster id derived from the cluster CA is pinned at enrollment. A `Welcome` for another cluster is refused.

The recovery for a control plane restored from older state is `spark-pulse-agent --reset-epoch` on the node, which a running agent picks up without a restart. A damaged `epoch` file stops the agent with status 2, which the unit's `RestartPreventExitStatus` keeps systemd from retrying; the same flag clears it. A damaged `control.term` row on the control plane is an error, never a reset to zero: the app starts with the agent layer off and says why in `GET /api/config`. The control plane's side of the term, and the lease it comes from in HA, are in [HA](control-plane-ha.md#terms-and-fencing).

The agent keeps a list of control endpoints, not one address: the `--control` targets, which it never drops, and the ones it learned from verified `Welcome` messages. The dial order and the standby hint are in [communication](control-plane-ha.md#a-standby-names-the-leader).

## The helper, relayed

The agent is a static musl binary and runs as the operator. NVML, a glibc library, and anything that needs root live in a second binary, `spark-pulse-helper`, run as socket-activated root units. The agent is a relay: `InvokeHelper` carries an encoded request it never decodes, so a new helper action needs no agent release. The control plane picks the unit from the action's declaration, and the helper checks the caller's uid before it reads a byte ([The helper](../reference/helper.md)).

## Installing and updating itself

There is no install script. `spark-pulse-agent install` lays the release out, writes the user unit, installs the sudoers drop-ins it is asked for (each checked with `visudo -cf`), enrolls and starts the unit; `--dry-run --json` reports every step without taking it. The SSH bootstrap uploads the binary and runs that command, and a join without SSH runs it as `install --join`. `install-helper` installs the helper's root units. `uninstall` removes what `install` wrote and keeps the identity unless asked. `render` prints the unit or a sudoers drop-in, for the doctor to compare.

An update travels on the stream, not SSH. `InstallBundle` unpacks the bundle beside the running release, checks that the new binary answers `--version`, repoints `current`, replies, and restarts its unit. A helper in the bundle is staged for the helper's own `UpdateHelper` action, which checks it before root runs it. The agent never starts or installs a helper by itself. The control node's agent is a child of the control-plane process and updates with the package.

## Two rules the agent's code follows

**Nothing that reads the machine may fail.** A node without `nvidia-smi` still answers, with an empty GPU list and a line in `unavailable` that says why.

**An absent measurement stays absent.** A DGX Spark reports `[N/A]` for GPU memory because the pool is unified. Every measurement is `optional` in the protocol, so absence is representable and never becomes a zero.

## Deciding stays on the control plane

`ListSnapshot` returns names and sizes and no verdict. Whether a listing means *verified*, *partial* or *absent* is decided by `hub_cache` against the manifest the control plane holds. There is one verifier, in Python, and a directory listing cannot disagree with itself.
