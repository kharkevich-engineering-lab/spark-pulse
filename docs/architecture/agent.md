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

Every command carries an epoch — the controller's term, persisted in the database (`meta`, `control.term`) and strictly increased in one transaction at every control-plane start (`agent/control_state.py`) on a single control plane; with several replicas it is the leader lease's term. The agent refuses any command carrying an epoch lower than the highest it has seen. Fencing happens **at the resource**, by the process that owns the Docker daemon, so a command from a control plane that has since been replaced cannot act even if it is still in flight. With one control plane there is no leader election to be on the wrong side of; with several replicas the lease's term is the epoch (see [Control-plane topologies and HA](control-plane-ha.md)).

The highest epoch an agent has seen is kept in an `epoch` file beside its identity (0600, written atomically and made durable *before* the agent acts on it), so a restart does not forget it. Once any non-zero epoch is known, a command carrying epoch 0 is refused as well, and a `Welcome` carrying an older epoch ends the session: the agent logs `welcome epoch N older than stored M`, keeps its mark and redials at its slowest backoff. The agent also sends its stored mark as `Hello.known_epoch`; a control plane whose own term is lower does not refuse a node the ledger has accepted: it raises its term to `max(stored, known_epoch) + 1`, logs it, and the node attaches on that `Welcome` (a fresh or restored database converges). Authorisation refuses a node that is not accepted before its `known_epoch` is read, so no such node is ever a floor (the servicer keeps a defensive refusal after that check, unreachable while authorisation holds); each node may raise the term once per process (a repeat is refused, so repeated dials do not ratchet it), and a jump larger than 2^32 is refused with `FAILED_PRECONDITION` and logged (one error per node per process, no flapping, nothing queued) and says to run `spark-pulse-agent --reset-epoch` on the node. `--reset-epoch` removes the file and writes an `epoch.reset` marker; a running agent re-reads the file before each dial and lowers its in-memory mark only when that marker exists (then deletes it), so it reconnects on its next attempt without a restart. A file that vanished without the marker is treated as damage: the agent keeps its mark, writes it back and logs an error. The file is written under a lock and never to a value not above the stored one. A `Cancel` carries the controller's epoch and is fenced like a command (epoch 0 is not fenced: a cancel only stops work), so a superseded control plane cannot cancel work either. If the agent cannot write a new epoch to disk it keeps the session (heartbeats flow, the node stays visible) and refuses any command carrying the new epoch with `EpochPersistError` until the write works; the error is logged naming the directory. A configuration error an operator must fix by hand (an `epoch` file that exists but does not parse, a missing `--control`) exits with status 2, which the unit's `RestartPreventExitStatus` keeps systemd from retrying. That is the recovery for a control plane restored from older state. If the file exists but does not parse the agent refuses to start with status 2 and names it (an I/O error exits 1, so systemd retries), rather than treating it as 0; run `spark-pulse-agent --reset-epoch --dir <identity dir>` (it removes the file, leaves the marker, and touches nothing else) to accept that the node has seen no epoch. A missing file is 0, and a new identity starts again from 0.

An agent holds a **list of control endpoints**, not one address (#281): the operator's `--control` targets, re-read at every start, plus the *learned* ones, which are all that `control_endpoints` in `identity.json` holds. `--control` and `--enroll-target` take a comma-separated list; a changed `--control` is the authoritative seed. Dial order is a pending hinted leader, the last endpoint that welcomed the node, the operator's targets, then the learned ones, with the existing jittered backoff. The operator's own `--control` targets are never dropped; the rest is learned, and each mTLS-verified `Welcome` replaces the learned part with the address that sent it plus `Welcome.endpoints` (validated, capped at 32), so a retired replica stops being dialled (a `Welcome` that advertises nothing keeps the learned list and only adds its sender). More than two `NotLeader` hints in a row without a `Welcome` back off instead of being followed promptly. An enrolment call that ends in DEADLINE_EXCEEDED, CANCELLED or UNKNOWN may have been acted on, so the same target is asked once more and then the transport error is reported; `not the leader` moves straight on, and an UNAVAILABLE the server marked with the `x-spark-pulse-refunded` trailer (it failed after redeeming and gave the token back) is asked once more on the same target and then moves on; an unmarked UNAVAILABLE after the request went out is treated like the uncertain statuses (same target once, never another); INTERNAL is final. A `--control` or `--enroll-target` with nothing usable in it exits 2 naming the value. A session that had been welcomed and then drops restarts from the last good address; only a dial or handshake that never got a `Welcome` moves on, and a hint that names nothing to dial counts as such a failure (backoff applies). A standby answers the first frame of a session with `NotLeader{leader, endpoints, term}` and closes; the agent dials the hinted leader, never persists a hint until a `Welcome` from that address succeeds, and drops a hint whose term is older than the epoch it holds. `Enroll` and `Renew` against a standby are refused with `FAILED_PRECONDITION` `not the leader` and the hint in trailing metadata (`x-spark-pulse-leader`, `-endpoints`, `-term`); the enrolment loop moves to its next target, the token unspent. A single control plane (the default) never sends `NotLeader`; a standby does, through `ControlPlaneServer(leader_check=...)`, which the lease supplies.

The cluster id is not stored: it is derived from the cluster CA's public key (the first 16 bytes of the SHA-256 over the SubjectPublicKeyInfo of the first certificate of the bundle, the CA the control plane signs with, formatted as a UUID; an authority added for a rotation does not change it; `identity.cluster_id_of`). It survives a database reset or restore because the CA does, and it changes exactly when the CA changes, which already forces every node to re-enrol. An agent keeps the id it was told in `identity.json` (`cluster_confirmed`, set at enrolment, where the id is the digest of the CA the pin just checked): the agent recomputes the id from its own pinned CA and confirms an id only when it equals that digest, at enrolment or from the first `Welcome` whose epoch it accepts after an upgrade (an older control plane's per-start uuid is accepted for the session and never pinned), and from then on a `Welcome` naming another cluster is refused, logged, and the agent redials at its slowest backoff. There is no protocol change for that refusal, so the control plane sees the session attach and then drop (a short connected-to-disconnected flap, once per slow redial) until the node is re-enrolled. With several replicas the lease's term becomes the source of the epoch behind the same function ([the HA record](control-plane-ha.md), #284). A damaged `control.term` row is an error, never a reset to zero: the app still starts with the agent layer disabled, the log and `GET /api/config` (`agent_layer.error`) say why, and the operator repairs the row or runs `spark-pulse-agent --reset-epoch` on the nodes. The hub never sends epoch 0.

## What it can be asked

Container operations — the set a `DockerService` publishes, so the two implementations are signature-identical:

```
run_container · ensure_directories · stop_container · get_container_status
exec_in_container · copy_to_container · get_logs · list_managed_containers
get_container_by_deployment · get_container_by_recipe
image_exists · image_info · list_images · pull_image · remove_image
```

And what the *machine* answers, which has no Docker equivalent:

| Command | Answers |
|---|---|
| `GetFacts` | What the node **is** — GPU count, memory size, kernel. Asked once, at enrolment. |
| `GetNodeStats` | What it is **doing** — utilisation, temperature, free memory, disks, GPU processes, memory pressure (PSI) and reclaim counters. An `include` list of sections limits what is read (pressure only when named); the pressure sampler asks for `proc_pressure` only, which starts no process. |
| `ListSnapshot` | The files of one model snapshot: path, resolved size, symlink?, does it resolve?, optionally sha256. |
| `RemoveSnapshot` | Delete a revision (leaving shared blobs) or a whole repository. |
| `TerminateProcess` | Signal one process. For the stray holding VRAM that no deployment claims. |

`GetFacts`, `GetNodeStats`, the snapshot pair and `TerminateProcess` are answered even when Docker is down — a node whose daemon has died is exactly when an operator wants to see its GPU and its free space.

## Two rules the agent's own code follows

**Nothing that reads the machine may fail.** A node without `nvidia-smi` still answers, with an empty GPU list and a line in `unavailable` saying why. A panel showing nothing is a worse answer than one saying what it could not read.

**An absent measurement stays absent.** A DGX Spark reports `[N/A]` for GPU memory because the pool is unified. Every measurement is `optional` in the protocol, so absence is representable and never becomes a zero.

## Deciding stays on the control plane

`ListSnapshot` returns names and sizes and **no verdict**. Whether a listing means *verified*, *partial* or *absent* is decided by `hub_cache` against the manifest the control plane already holds.

The arrangement this replaced shipped `hub_cache.py` to each node over SSH and ran it there — a second copy of the verifier on a machine that may not have the interpreter for it. Re-implementing the verifier in Rust would have been a third. A directory listing cannot disagree with itself.
