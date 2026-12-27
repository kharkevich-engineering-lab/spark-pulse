---
title: Control-plane topologies and HA
description: The three ways to run the control plane, the leader lease and the fence that keeps a replaced leader from acting, the standby proxy, shared state, and what each failure does.
---

How to set HA up and repair it is in the [HA runbook](../guide/ha-runbook.md). The wire between an agent and a replica is in [How nodes and the control plane talk](communication.md). This page is how the design works and what each failure does.

## Topologies

1. **Colocated**, the default. One process, its own agent over loopback, the `is_control_plane` row.
2. **Control-only plus agent-only GPU nodes.** The control machine runs no engines (`control_plane.agent: off`). Nodes join without SSH.
3. **HA.** Several replicas on one PostgreSQL database, one leader. Replicas run no agent of their own. A GPU machine on a replica's host runs a normal agent.

[Topologies](../guide/topologies.md) says when to choose each.

## The database

PostgreSQL is required for more than one replica. SQLite means exactly one: the lease refuses a second process on the file, `--workers` above 1 is refused, and a SQLite file on shared storage is never supported. The database is the single point of failure, so use synchronous replication or a managed HA PostgreSQL. A failover to an older copy can bring the lease row back older than agents have seen, which the term floor below repairs.

A `database_url` through a transaction-mode pooler is not supported: schema startup takes a session-level advisory lock, and the driver's prepared statements are not turned off.

## The lease

One `control_lease` row holds the holder, its URL, a **term** and an expiry. Acquiring and renewing are one conditional `UPDATE` on the database's clock, so replicas never compare their own clocks. The statement is built once with SQLAlchemy expressions and compiled for each dialect (`greatest` and `now() + interval` on PostgreSQL, `max()` and `datetime('now', …)` on SQLite).

| Timing | Value |
|---|---|
| Renew attempt | every 3 s |
| Lease TTL | 15 s |
| Self-fence | 10 s after the start of the last successful renew |

- **Zero rows updated means not leader.** The holder id is unique per process start (host, pid, a random nonce), so a restarted replica never renews its predecessor's lease. It acquires once the old lease has lapsed or been released, and always takes a higher term. A term therefore rises on every process start, which is how a restarted leader fences its own predecessor's commands.
- **The self-fence.** A leader is a leader only while its own clock says fewer than 10 s have passed since it sent the last successful renew. The clock is `CLOCK_BOOTTIME`, which counts time suspended, so a frozen VM wakes knowing the lease is gone. Off Linux a replica refuses to run in HA. On a failed or slow renew the replica stops its loops, stops accepting agent sessions, closes the streams, and keeps trying as a candidate.
- **Re-check after a gap.** Before the first command after more than 3 s without a successful renew, the leader re-reads the lease and proceeds only if it still holds it at its term.
- **A graceful stop releases** the lease, so a handover is immediate.
- **Record writes are fenced too.** Each run-record write checks the lease row for this holder and term in the same transaction, so a deposed leader cannot commit one.
- **Only the leader migrates the schema.** A replica on newer code than the database creates missing tables and leaves the steps to whoever leads. A replica older than the database says so once and keeps waiting, polling the schema version, without exiting ([Persistence](persistence.md#the-schema-has-a-version)).

## Terms and fencing

The term is the fencing epoch every command carries. An agent refuses one below the highest it has seen ([The node agent](agent.md#fencing)), so a leader that was replaced cannot act, even with a command already on the wire. Two replicas cannot hold equal terms, because the term is unique per acquisition and agents accept equal epochs.

The **term floor** keeps the term above what the agents have seen. The leader takes the highest `Hello.known_epoch` from accepted nodes, capped at 2^32 per jump, as `:floor`. A new term is `greatest(term, floor) + 1`, and a live lease whose term is below the floor is raised to `floor + 1` at the next renew. A leader that learns of a higher epoch, such as after a database restore, converges without waiting for a lapse. A `STALE_EPOCH` refusal carrying an agent's epoch does the same.

The fence is not zero-width. An agent that has not yet heard the new term accepts a command from a zombie that wakes between its `is_leader()` check and the socket write. The new leader's first sweep contacts every connected agent with the new term.

## Agents and the leader

An agent keeps one session, to the leader. A plain load balancer on the agent port is enough, because a standby that receives a session answers `NotLeader{leader, endpoints, term}` on the first frame and closes. The agent's dial order is the last good endpoint, a hinted leader, the learned list, then the original enrollment target, with jittered back-off.

- The endpoint list is updated only from an mTLS-verified `Welcome`.
- A hint is something to dial. It is persisted only after a `Welcome` from that address succeeds, and it carries the term, so an agent drops a hint older than the one it holds.
- A standby runs no hub and parses nothing beyond the `Hello` it must answer.

## A standby names the leader

A standby serves only what needs no state, and proxies the rest to the leader.

| Surface | On a standby |
|---|---|
| The app, `/assets/*`, `/static/*` | Served locally. |
| `/health` | Served locally with a `role`. `?role=leader` answers 503 on a standby, for a balancer. |
| `/.well-known/oauth-*` | Served locally, advertising the public issuer, never the replica. |
| `/api/*`, `/sse/*`, `/mcp`, `/oauth/*`, `/auth/*`, `/agent/*` | Proxied to the leader. |

Nearly every read goes to agents through the hub, which lives in the leader, so a local read on a standby would be wrong or stale. Every request lands on the leader, so a client reads its own writes. Standbys give availability, not read scale.

**gRPC is never proxied.** The agent session, `Enroll` and `Renew` run on the agent port. `/agent/` on the web port is only the public binary and bundle downloads.

The proxy is an HTTP reverse proxy with a replica-to-replica header, `X-Spark-Pulse-Proxy`, an HMAC under a subkey of the cluster key bound to the method, path and a timestamp, short-lived (`spark_pulse/leader_proxy.py`):

- `ProxySignature` is outermost on every replica. It refuses a request that carries the header without a valid signature, and every such request on a process with no cluster key.
- `LeaderProxy` sits inside `CsrfMiddleware`. In HA, on a non-leader, it forwards to the URL the lease row holds. An unknown leader answers 503 with `Retry-After`.
- The client's `Origin`, `Cookie` and `Authorization` pass through unchanged, so CSRF and sign-in checks run on the leader. The signature also covers the scheme, host and client the standby saw, and the leader drops unsigned `X-Forwarded-*` headers.
- The advertise URL must be `https://`. An `http://` URL refuses to start.

SSE streams drop on failover, and `deployment_events` backfills. MCP has no session id, so a failover fails one request.

## The certificate authority across replicas

`cluster.ha_mode()` is PostgreSQL plus `SPARK_PULSE_CLUSTER_KEY_FILE`. The CA's key is sealed in the database under the cluster key (AES-GCM, the purpose and the row bound in as associated data), so a database dump alone cannot sign, and the trust bundle and the CA hash are identical on every replica. Losing the key means re-enrolling every node. `cluster.subkey(purpose)` derives a key per purpose with HKDF-SHA256: `ca-seal`, `proxy-mac`, `confirmation`, `config-secrets`, `ssh-seal` and `key-id`.

Only the leader issues node certificates. Each replica signs its own listener certificate. The CA's public key gives the cluster id every agent pins. `spark-pulse cluster key generate` writes the key (0600, never overwritten), and `spark-pulse cluster key rotate --new <file>` re-seals every sealed row under a new key, leaving the CA and the node certificates unchanged.

## Shared state

In HA, what is a per-machine file in a single-node install lives in the database. A colocated install keeps its files unchanged and creates none of these rows. The first HA start imports the files once and records a `meta` marker in the same transaction as the rows, so deleting a row never re-imports. The files are left in place, and the secrets in them are scrubbed.

- **Settings and secrets** (`config_store.py`): one versioned settings row and one sealed secrets row, written in one transaction. One catalogue decides what is secret (`hf_token`, the other secrets-file keys, `oidc_client_secret`, and the credential fields of each `model_sources` entry). An unreadable file aborts the import and startup refuses with the reason, rather than running on empty settings. `spark-pulse cluster adopt-settings` imports another replica's files explicitly.
- **Recipes, mods and registries** (`library_store.py`): one row per file, keyed by kind and path with a SHA-256. `registries.yaml` is sealed, because it holds credentials. Each replica's files are a rendering of the rows. A file the rows do not hold is moved to `~/.config/spark-pulse/library-pruned/<stamp>/`, never deleted. The OCI collection cache stays per machine.
- **The SSH identity and known hosts** (`agent/ssh_store.py`): the bootstrap key pair is one row, the private half sealed, and host keys are rows. A replica that already has a key file imports it, because it is the one nodes trust.
- **Pending sign-ins and MCP tasks**: `auth_pending`, `oauth_pending` and `mcp_tasks` are tables in every mode, so a login or consent that splits across replicas, or a leader change between its halves, loses nothing. Taking a pending row is one `DELETE … RETURNING`, so of two replicas answering the same callback exactly one wins. Each pending table holds at most 1000 live rows, and past that a new login is refused `429` with `Retry-After`.
- **MCP confirmations** (`mcp_confirm.py`): the `requestState` is signed with the `confirmation` subkey, and in HA a spent confirmation is a row, so of two replicas spending one confirmation exactly one wins.

## Joining and approval

A node that redeems a join token lands in `awaiting_approval` unless the token is `preapproved`. It gets a certificate, because it needs an identity to hold a session, but it receives no `Welcome` and no commands, cannot be placed on, and is refused on every mTLS surface that checks the ledger (the registry, bundle and file endpoints, and `Renew`, which neither refuses nor extends the certificate of a node that is not accepted). An operator admits or denies it on the node's page. A join command travels through a terminal, history or a chat, so approving a node is how the operator confirms that the machine that redeemed the token is the one they meant.

The token carries the CA's SPKI hash. The joiner fetches the CA with verification off, hashes it, compares, re-handshakes verifying against it, and only then redeems. There is no flag to skip it. The agent binary and the bundle are fetched before the node trusts the CA, so they are trusted only by the SHA-256 the printed command carries. A reimaged node is still denied by the hardware fingerprint ([Security](../guide/security.md)).

## Dedicated control nodes

`schedulable: false` keeps a node's row and its agent but never places a run on it. `control_plane.agent: off` removes the control machine as a node entirely, with no row, no agent and no image registry. In HA the registry's host moves with the leader, so it defaults to `off` or a named node.

## Failure matrix

| Failure | What happens | Bound |
|---|---|---|
| Leader paused past the TTL | A standby takes the lease at term N+1. The woken leader's `is_leader()` is false at its next check, and commands it still sends carry N and are refused by agents that have seen N+1. | Agents not yet contacted, and a pause between the check and the write. |
| Leader crashes | The lease lapses within 15 s, a standby acquires, agents redial, and the reconciler picks up in-flight deploys. | Streams drop and in-flight commands fail definitely. A graceful stop releases at once. |
| PostgreSQL unavailable | The leader self-fences within 10 s and closes agent streams. Standbys cannot acquire. The control plane is down and running engines are untouched. | The database is the single point of failure. |
| PostgreSQL restored or failed over to an older state | The term can regress and agents refuse it. | The term floor re-converges it. |
| Standby cannot reach the database or leader | It serves the app and health, answers proxied requests 503 with `Retry-After`, and never acquires. | `/health?role=leader` for the balancer. |
| Agents reach only a standby | `NotLeader` with no route to the leader, so nodes show unreachable. No split brain. | A second route in the endpoint list. |
| A login or consent splits across replicas | Proxied to the leader, with the state in the database. | None. |
| An MCP task is running when the leader changes | The new leader marks the lower term's `working` tasks `failed: control plane restarted`. | The task's stream lived on the old leader. |
| Two replicas believe they lead | Prevented by the conditional `UPDATE` on the database clock. | |
| The leader's VM is frozen past the TTL | `CLOCK_BOOTTIME` counts the freeze, so `is_leader()` is false on wake, and the first command re-checks the lease row. | A freeze between the re-check and the write. |
| A replica restarts quickly with the same host and pid | The holder id has a fresh nonce, so it waits for the lapse or the release and takes a higher term. | None. |
| An agent restarts while a zombie lives | The persisted epoch refuses the zombie's lower term. | Bounded by the new leader's first contact. |
| Cluster key lost or mismatched | The replica refuses to start in database mode, and proxy headers fail verification. | Fails closed. |
| Replica and schema version disagree | An older replica waits, polling, and does not start. Only the lease holder migrates. | |

## Repairing a damaged term

When the stored `control.term` is not a non-negative integer, the control plane still starts, with the agent layer off. Every node goes quiet, the app shows a banner with the reason, and `GET /api/config` reports `agent_layer: {available: false, error}`. A damaged value is never read as zero, because a reset would hand out terms the agents have already seen. Repair in this order:

1. **Repair the control plane's term.** Stop it and back up the control database (copy `~/.config/spark-pulse/spark-pulse.db`, or `pg_dump`). Set the `meta` row `control.term` to a non-negative integer at or above the highest epoch any agent has seen. `0` is safe only when no agent has ever held a term. Start the control plane again.
2. **Only if an agent then refuses the control plane's epoch**, run `spark-pulse-agent --reset-epoch` on that node. Do not run it on every node first.
