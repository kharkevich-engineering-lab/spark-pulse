# Control-plane topologies and HA

For what an agent and a replica say to each other, see [How nodes and the control plane talk](communication.md).

Status: decision record, accepted for epic #274 (spike #275). Date: 2026-12-06.

This page records the choices that every later issue of the epic builds on, each with its reason and the alternatives rejected. It is a decision record, not a guide: how to deploy HA is written up under #290 once it exists. Where an external claim is made it cites a page fetched while the record was written; claims that could not be confirmed are marked *(unverified)* and are to be checked by the issue that depends on them. Code references are to the checkout at the time of writing.

## Topologies

1. **Colocated** (the default, unchanged). One process, its own agent over loopback, the `is_control_plane` registry row.
2. **Control-only plus agent-only GPU nodes.** The control machine runs no engines; nodes join without SSH.
3. **HA.** N control-plane replicas on one shared database, one leader. `is_control_plane` keeps meaning the single colocated machine reached over loopback. HA replicas run no local agent (`control_plane.agent: off`); a GPU machine on a replica's host runs a normal agent.

## Decisions

| # | Decision |
|---|---|
| Database | PostgreSQL is required for more than one replica. SQLite means exactly one replica, enforced by the lease. No SQLite replication product is a substitute. |
| Lease | One `control_lease` row with a term, a conditional `UPDATE` on the database clock, no advisory lock. Renew attempt every **3 s**, TTL **15 s**, self-fence at **10 s** by a local monotonic clock from the start of the last successful renew. The term is the fencing epoch. |
| Agents | One session, to the leader. An endpoint list in the agent's identity plus a `NotLeader{leader, endpoints, term}` hint. A plain load balancer is enough. |
| Standbys | Proxy everything stateful to the leader. Serve only static assets, `/health` and the well-known metadata. |
| CA | Sealed in the database with a cluster key (HKDF subkeys per purpose). Each replica signs its own listener certificate; only the leader issues node certificates. |
| Join | A token join lands in `awaiting_approval` unless the token is `preapproved`. The CA hash is in the token string. |
| Shared state | In HA mode settings, secrets, content files, the SSH identity and known hosts live in the database. |

## What the code does today

These findings corrected the research that preceded this record and shaped the fence below.

- **The epoch was a constant** *(fixed in #280)*: the term is persisted and raised at every start, and the cluster id is a digest of the CA's public key.
- **The agent's fence is durable since #319.** The agent keeps its highest epoch in an `epoch` file, refuses epoch 0 once a non-zero one is known and ends a session whose `Welcome` carries an older epoch ([the agent page](agent.md#fencing)). The servicer reads `Hello.known_epoch` and raises the term above an accepted node's mark (capped, once per node per process); its refusal now applies only to a node that is not accepted or whose jump is over the cap. The `cluster_id` comparison on the agent was done in #280: an agent confirms only the id derived from its own CA and refuses a `Welcome` for another.
- **Equal epochs are both accepted** (`<`, not `<=`), so the term must be unique per acquisition, not per start.
- **State outside the database** that two replicas would not share: the OIDC `state`/`nonce` and return path (`spark_pulse/auth.py:44`), the OAuth pending authorisations (`oauth.py:90`), MCP tasks (`mcp_tasks.py:256-258`), and the per-machine files `settings.json`, `secrets.json` (HF token, OIDC client secret), custom recipes and mods, and `registries.yaml`.
- **`NodeState.PENDING` already means "token minted, not redeemed"** (`enrollment.py:78-90`), so admission needs another state name.

## Database: PostgreSQL for more than one replica

PostgreSQL is already the repo's scale path: `db.py` is SQLAlchemy over SQLite in WAL mode, `postgresql+psycopg` is supported and a dialect-compile test exists. k3s makes the same split: SQLite "cannot be used on clusters with multiple servers" and PostgreSQL is certified on 15.12, 16.7 and 17.3 ([k3s datastore](https://docs.k3s.io/datastore)); HA needs two or more servers on an external datastore ([k3s HA](https://docs.k3s.io/datastore/ha)); kine says "The SQLite and Memory backends support only a single Kine instance" ([kine](https://github.com/k3s-io/kine)). Kine's coordination is rows in SQL, wake-ups by an in-process channel and polling, with no PostgreSQL-specific locking or `LISTEN/NOTIFY` ([kine flow](https://raw.githubusercontent.com/k3s-io/kine/master/docs/flow.md)), which supports a lease row.

Rejected:

- **SQLite on shared storage.** Network-filesystem locking "has been known to operate incorrectly ... This has led to database corruption"; SQLite is "not tested in across-a-network scenarios" and recommends a client/server engine such as PostgreSQL ([SQLite over a network](https://www.sqlite.org/useovernet.html)). WAL also needs same-host shared memory *(unverified)*.
- **Litestream.** Disaster recovery, not HA: "Each database replicates to a single replica destination", asynchronously, and the read-only VFS is read-only ([Litestream](https://litestream.io/how-it-works/)). A backup choice for a single-replica install, not shipped.
- **LiteFS.** Pre-1.0 and "outside our scope of support"; a stale machine taking the lease "may cause a database rollback and permanent data loss" ([LiteFS](https://docs.fly.io/litefs)). It adds a second lease layer, a FUSE mount and a Consul dependency *(unverified)*.
- **rqlite.** "Not a drop-in replacement": writes only through its HTTP API and explicit `BEGIN/COMMIT/ROLLBACK` "officially unsupported" ([rqlite FAQ](https://rqlite.io/docs/faq/)); the repo's SQLAlchemy transactions would need a custom dialect.
- **Embedded etcd/Raft.** A second consensus system beside a database that is needed anyway.

PostgreSQL features the design uses and refuses:

| Feature | Use |
|---|---|
| Single-statement conditional `UPDATE ... RETURNING` on the database clock | The lease. The same statement works on SQLite (`datetime('now')`, `max()`). |
| Advisory locks | No. See the lease section. |
| `LISTEN/NOTIFY` | No. Delivery goes only to currently listening sessions, payload under 8000 bytes, after commit ([NOTIFY](https://www.postgresql.org/docs/current/sql-notify.html)); `LISTEN` is "Never" supported under PgBouncer transaction pooling ([PgBouncer](https://www.pgbouncer.org/features.html)). The reconciler nudge stays in process. If ever used, a hint with a poll kept. |
| `FOR UPDATE SKIP LOCKED` | No. One leader makes work claiming unnecessary; the manual calls it an "inconsistent view of the data" suited to queue-like tables ([SELECT](https://www.postgresql.org/docs/current/sql-select.html)). A candidate only if scheduled deploys or MCP tasks become multi-consumer. |
| Pooler compatibility | A constraint. The lease row holds no session state. k3s notes PostgreSQL "requires prepared statement support" behind poolers ([k3s datastore](https://docs.k3s.io/datastore)); a `database_url` through a transaction-mode pooler is **not supported for now**: schema startup (`db._startup`) takes a session-level `pg_advisory_lock`, and nothing in the product sets psycopg's `prepare_threshold=None`. Only the topology test does both by hand (`tests/integration/test_topology_agent.py`, its `through_pgbouncer` fixture: startup on the direct URL, then the lease, fence and OAuth paths through PgBouncer in transaction mode). |

**Risk: lease rollback on a database failover.** If PostgreSQL fails over to an asynchronous replica, the lease row can come back older than agents have seen. Both mitigations are adopted: document synchronous replication (or managed HA PostgreSQL) for the control database, and make the term self-healing through the floor below.

## Lease: a row with a term, not an advisory lock

```sql
-- acquire or renew; all times are the database's clock, never the replica's.
-- :me is unique per process start (see below).
UPDATE control_lease
   SET holder = :me, url = :url,
       term = CASE
                WHEN holder = :me AND expires_at > now() AND :floor <= term THEN term
                WHEN holder = :me AND expires_at > now()                    THEN :floor + 1
                ELSE greatest(term, :floor) + 1
              END,
       expires_at = now() + interval '15 seconds'
 WHERE name = 'leader' AND (holder = :me OR expires_at <= now())
RETURNING term;
```

- Zero rows means not leader. Insert-if-absent handles first boot. A term changes only on a change of holder, after a lapse, or when agents report a higher floor, so it is stable in normal operation and unique per acquisition. **The floor is applied on renew as well as on acquire**: the second branch raises the term of a live lease to `:floor + 1` mid-lease, so a leader that learns of a higher epoch from an agent (a database restored from an older state) converges on the next renew instead of waiting for a lapse. Releasing and reacquiring would reach the same term but opens a gap in which nobody leads.
- **The holder id is unique per process**: host, pid and a random nonce drawn at start. **A fresh process never renews as the old holder**: a restarted replica has a new id, so its first statement takes the `ELSE` branch, which acquires only once the previous lease has lapsed or been released, and always bumps the term. A term therefore rises on every process start, which is what makes a restarted leader fence its own predecessor's in-flight commands.
- **One construct per dialect, in SQLAlchemy expressions.** The statement is built with `func.now()` and `case()`, and the dialect-specific parts are compiled per dialect: `greatest` is `func.greatest` on PostgreSQL and a two-argument `max()` on SQLite; the interval is `now() + interval '15 seconds'` on PostgreSQL and `datetime('now', '+15 seconds')` on SQLite (text-compared, so stored in the same format). `tests/test_db_and_sessions.py`'s dialect compile test must cover `control_lease` and this statement for both dialects (#284).
- **The database clock decides expiry.** Kubernetes avoids wall-clock comparison by observation; a SQL lease can use the one primary's clock and get the same no-skew property. After a failover to a different primary the clock domain changes slightly; the term floor covers it.
- **Self-fence by a clock that counts suspension**, started before the renew request is sent: leader if and only if `now < t_sent_last_ok + 10s`. The clock is `CLOCK_BOOTTIME` (`time.clock_gettime(time.CLOCK_BOOTTIME)` on Linux), not `time.monotonic()`, because `CLOCK_MONOTONIC` does not advance while the machine is suspended and a frozen VM would wake believing it had 8 s left of a lease that expired minutes ago. Off Linux the replica refuses to run in HA mode. On a failed or slow renew the replica stops its loops, stops accepting agent sessions, closes the streams, sets `is_leader()` false, and then keeps trying as a candidate. A leader relies on its own conservative bound, never on an `expires_at` it read; the 5 s gap to the TTL covers the renew round trip.
- **Re-check before acting after a gap.** Before the first command it sends after any gap longer than the renew interval (3 s) with no successful renew, the leader re-reads the lease in the database and proceeds only if it still holds it at its term. A freeze cannot be detected from inside the frozen process, so this closes the window between the clock check and the write for every pause long enough to matter; the agent-side fence bounds the rest.
- **Graceful shutdown releases** (`expires_at = now()`), as Kubernetes' `ReleaseOnCancel` does, so handover is immediate.
- **Term floor.** `:floor` is the highest `Hello.known_epoch` seen from agents, accepting only identities that are enrolled and accepted and capping the size of one jump so a single agent cannot push the term arbitrarily. On a `STALE_EPOCH` refusal carrying the agent's epoch the leader raises its own term and republishes. If a `known_epoch` exceeds the current term and the row says another holder has a higher term, the replica steps down. The Python servicer reads `known_epoch` (#280): a floor from an accepted identity raises the persisted term, capped at 2^32 per jump, and the hub updates its epoch while holding it; #284 moves the same function onto the lease row.

### Why not an advisory lock

- A session-level advisory lock is held "until explicitly released or the session ends", ignores transaction rollback and stacks per holder ([explicit locking](https://www.postgresql.org/docs/current/explicit-locking.html)). A lost connection drops it server-side but the holder is not told, and a half-open TCP connection keeps it until the server notices *(unverified)*, which no TTL of ours bounds.
- It stores no holder, URL or term, and a standby needs the leader's address, so a row is needed anyway; the lock cannot be the fencing token.
- Session-level advisory locks are "Never" supported under PgBouncer transaction pooling ([PgBouncer](https://www.pgbouncer.org/features.html)), and SQLite has none, so it would mean two code paths.
- Kleppmann's argument applies to any lock with a timeout, advisory included: a paused holder wakes believing it still holds it, and only a monotonically increasing token checked at the resource is safe ([Kleppmann](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html)). Using both a lock and a lease adds complexity with no safety, since the fence is at the agent.

### Timings, from Kubernetes

The kube-controller-manager defaults are lease duration 15 s, renew deadline 10 s and retry period 2 s; the lease duration is "effectively the maximum duration that a leader can be stopped before it is replaced" and the renew deadline "must be less than the lease duration" ([kube-controller-manager](https://kubernetes.io/docs/reference/command-line-tools-reference/kube-controller-manager/)). client-go tolerates "arbitrary clock skew" but not skew rate, retries renewal up to the renew deadline and then calls `OnStoppedLeading` ([leaderelection.go](https://raw.githubusercontent.com/kubernetes/client-go/master/tools/leaderelection/leaderelection.go)). A 5 s renew attempt would leave one retry before 10 s, so the attempt is every **3 s**; TTL 15 s; self-fence 10 s.

### The agent-side fence, hardened

The lease alone does not fence; the agent refuses, so the refusal must be durable.

1. Persist the agent's high-water epoch and load it at start. **Done in #319.**
2. Refuse epoch 0 once any non-zero epoch has been seen. **Done in #319.**
3. Compare `cluster_id`: an agent enrolled in cluster X refuses a `Welcome` for cluster Y and stays down (#280). The id is a digest of the CA's public key, so it is the same on every replica that shares the CA and survives a database restore.
4. Apply the epoch check to `Welcome`, not only commands. **Done in #319.**

The residual window is bounded, not zero: an agent that has not heard the new term accepts a command from a zombie that wakes between its `is_leader()` check and the socket write. The new leader's first sweep contacts every connected agent with the new term.

## Agents and the leader

| Option | Verdict |
|---|---|
| **A. One session to the leader; endpoint list; `NotLeader` hint** | Chosen. The hub stays single-process, which matters because `service_for(node).x()` is a synchronous call from hundreds of sites. |
| B. A session to every replica | Rejected. The leader's commands would have to be routed to whichever replica owns each stream: the distributed hub, rejected. |
| C. One stable name (LB, DNS, VIP) only | The default deployment. k3s documents "a fixed registration address" and agents with a client-side balancer ([k3s HA](https://docs.k3s.io/datastore/ha), [architecture](https://docs.k3s.io/architecture)). A TCP balancer cannot tell a leader from a standby; the `NotLeader` hint makes it sufficient, and the list is the fallback when the name is down. Nomad likewise configures a server list ([Nomad client](https://developer.hashicorp.com/nomad/docs/configuration/client)). |

Rules: the list is updated only from an mTLS-verified `Welcome`; a `NotLeader` hint is a thing to dial and is persisted only after a `Welcome` from that address succeeds; the hint carries the term so an agent drops one older than it holds; a standby runs no hub and parses no more than the `Hello` it must answer, as Vault standbys run no cluster listeners ([Vault HA](https://developer.hashicorp.com/vault/docs/concepts/ha)); dial order is last good, hinted leader, list, original enrol target, with jittered backoff.

## Standbys: proxy everything stateful

| System | Follower behaviour |
|---|---|
| Nomad | Followers forward to the leader; opt-in `?stale` lets any server answer ([consensus](https://developer.hashicorp.com/nomad/docs/concepts/consensus), [consistency](https://developer.hashicorp.com/nomad/api-docs#consistency-modes)) |
| Consul | Strongly consistent by default; `stale` is "consistent to within 50 milliseconds ... no upper limit" ([consistency](https://developer.hashicorp.com/consul/api-docs/features/consistency)) |
| Vault OSS | Standby forwards over mutually authenticated TLS; a 307 redirect is the fallback ([HA](https://developer.hashicorp.com/vault/docs/concepts/ha)) |
| Vault Enterprise | Performance standbys serve reads locally, Enterprise only ([performance standby](https://developer.hashicorp.com/vault/docs/enterprise/performance-standby)) |
| Kubernetes | Every apiserver is active behind a TCP balancer ([kubeadm HA](https://kubernetes.io/docs/setup/production-environment/tools/kubeadm/high-availability/)) because state is in etcd ([API concepts](https://kubernetes.io/docs/reference/using-api/api-concepts/)); only controllers are leader-elected via Leases ([Leases](https://kubernetes.io/docs/concepts/architecture/leases/)) |

Systems with a non-replicated in-memory hub forward; "every replica serves" needs linearizable shared state and a stateless server. Spark Pulse's hub (live agent streams) is the Nomad and Vault case. Almost no `/api` read is database-only: stats, caches, presence, status and logs go to agents through the hub, and recipes, settings and the HF token come from files. A local read on a standby would be wrong or divergent for nearly everything.

| Surface | Standby |
|---|---|
| SPA, `/assets/*`, `/static/*` | Serve locally. |
| `/health` | Locally, with a `role` field; `?role=leader` answers 503 on a standby for balancer use. |
| `/.well-known/oauth-*` | Locally, advertising the public (balancer) issuer, never the replica. |
| `/api/*`, `/sse/*`, `/mcp`, `/oauth/*`, `/auth/*`, and the agent binary and bundle downloads under `/agent/` | Proxy. SSE streams drop on failover and `deployment_events` backfills. MCP has no session id, so a failover fails one request. The `/oauth` and `/auth` pending state is in the database (#286), and consent is bound to the session that saw it. |

**gRPC is never proxied.** The agent session, `Enroll` and `Renew` run on the agent port, not the HTTP port; a standby answers the first frame with `NotLeader{leader, endpoints, term}` and closes. `/agent/` on the web port is only the public binary and bundle downloads.

Transport: an HTTP reverse proxy at the edge with a replica-to-replica header, an HMAC under an HKDF subkey of the cluster key bound to method, path and timestamp, short-lived. The client's `Origin`, `Cookie` and `Authorization` pass through unchanged so `CsrfMiddleware` and `AuthMiddleware` run on the leader (`tests/test_security_boundaries.py` is the contract). The leader drops unsigned inbound `X-Forwarded-*` headers; a standby proxies only to a `url` found in `control_lease`; an unknown leader answers 503 with `Retry-After`. In HA mode the lease's advertise URL must be `https://`, the operator terminating TLS, and an `http://` URL refuses to start. A redirect is rejected as the default: browsers' `Origin` and cookie scope, EventSource and MCP clients do not all follow a 307 on POST reliably *(unverified)*, and it exposes replica addresses.

Every request lands on the leader, so a client reads its own writes, as the single-process app does today; that is the deciding argument. Standbys give availability, not read scale. Local reads are out of scope; if ever wanted they follow Nomad and Consul: an explicit per-request opt-in, a staleness header and only provably database-only routes (none today).

## CA across replicas

| Option | Verdict |
|---|---|
| **A. CA key sealed in the database with a cluster key given to every replica** | Chosen (#283). AES-GCM, 32-byte key from file or env; a database dump alone cannot sign; the trust bundle and CA hash are identical everywhere. Losing the key means re-enrolling every node. HKDF subkeys per purpose, including the proxy HMAC. |
| B. Shared file or secret-manager mount | A second `CertificateStore` for operators with Vault or Kubernetes secrets; not the default. |
| C. Per-replica intermediates under an offline root | Best blast radius, but needs an offline root and an enrolment ceremony per replica; over-engineered for tens of nodes. Revisit with HSM/KMS, out of scope in #283. |

Only the leader issues node certificates; each replica signs its own listener certificate. `Enroll` and `Renew` are gRPC, so a standby answers `NotLeader` rather than proxying (see standbys). The cluster key and the database together are the CA, so PostgreSQL credentials sit in the same trust tier.

**What #283 implements.** `cluster.ha_mode()` is PostgreSQL plus `SPARK_PULSE_CLUSTER_KEY_FILE`; `spark-pulse cluster key generate` writes the 32-byte key (0600, never overwritten), and `spark-pulse cluster key rotate --new <file>` re-seals every sealed row under a new key with the CA and node certificates unchanged (#442; the `key-id` purpose names a key in the rotation marker and seals nothing). `cluster.subkey(purpose)` is HKDF-SHA256 with a fixed `info` per purpose (`ca-seal`, `proxy-mac`, `confirmation`, `config-secrets`, `ssh-seal`, `key-id`); `cluster.seal`/`unseal` are AES-GCM under a subkey with the purpose and the row bound in as associated data. `agent/ca_store.py` has `FileStore` (default, unchanged, no rows) and `DbStore` (`cluster_ca`: certificate in the clear, key sealed; `issued_certificates`: the leader's issuances, metadata sealed). A wrong key, a tampered row or a swapped certificate refuses to start; a database holding a sealed CA with no key is refused rather than answered with a file CA; a database start beside an unadopted file CA refuses rather than minting another. `spark-pulse cluster adopt-ca` imports the file CA once (marker `cluster.ca_adopted` in `meta`, so deleting the row does not re-import it) and refuses over a different CA. Each replica signs its own listener certificate at start from the shared CA; `Enroll` and `Renew` answer `NotLeader` on a standby (see [the agent page](agent.md)). Settings, secrets and the SSH identity follow in [shared state](#shared-state-settings-secrets-the-ssh-identity-and-mcp-confirmations).

**Configuration and content files.** `settings.json`, `secrets.json`, `registries.yaml`, custom recipes and mods, the SSH identity and known hosts, and the OCI collection cache are per machine; with N replicas they diverge and a leader change would silently change the effective configuration (the HF token, the recipe set). In HA mode they live in the database, secrets sealed with the cluster key, behind the same store abstraction, chosen by the same "PostgreSQL plus cluster key" condition. The schema carries a version (`db.SCHEMA_VERSION`, see [persistence](persistence.md#the-schema-has-a-version)): only the lease holder migrates, on taking the lease, and a replica older than the database says so once and keeps waiting, polling the schema version, rather than starting (`app._acquire_before_runtime`); it never exits on its own.

## Shared state: settings, secrets, the SSH identity and MCP confirmations

Implemented by #292, #310 and #316. Everything below is HA mode only (`cluster.ha_mode()`); a colocated or single-replica install keeps its files byte for byte and creates none of these rows. `settings.json`, `secrets.json`, the bootstrap key and `known_hosts` stay the single-node source and are imported once, on the first HA start, into the database (a `meta` marker each, written in the same transaction as the rows, so deleting a row never re-imports and a crash never leaves a marker over nothing). The files are left in place.

- **Settings and secrets (`config_store.py`).** `FileConfigStore` and `DbConfigStore` implement one `ConfigStore` interface and `config` reads and writes only through it. Settings are one versioned JSON row (`cluster_settings`); everything secret is one sealed row (`cluster_secrets`), AES-GCM under the `config-secrets` subkey with the row name and version as associated data, so a dump without the cluster key recovers nothing, a wrong key or a copied version raises instead of reading as empty, and the two rows are always written in one transaction. One catalogue decides what is secret: `hf_token` and every other secrets-file key, the top-level settings `oidc_client_secret`, and the credential fields (`token`, `api_key`, `hf_token`, `password`, `secret`) of each `model_sources` entry; `split_settings` moves them into the sealed row on every write and `join_settings` merges them back, so the clear row holds none. A write is a compare-and-swap on the version, retried on a lost race; `PUT /api/settings` reaches the leader through the standby proxy. Reads are cached with the version as the invalidation token: a replica checks it at most once a second, from a running event loop on a background thread (a request never waits on the database), and a transient database error serves the last good value (a wrong key never does). `database_url` is per replica, not shared state: it is out of the shared row and the join, never sealed into the cluster store, and stays in each replica's own `settings.json` (0600), because it is how a replica finds the database at all; the files are always read first at process start for the same reason. A wrong cluster key or a failed import is never treated as a transient database error: the replica refuses rather than serving stale settings.
  **The import and the files.** The first HA start imports `settings.json` and `secrets.json` once (a `meta` marker in the same transaction as the rows). The files are read strictly: an unreadable file or one that is not a JSON object aborts the import with no marker and the reason in the log, and startup refuses with it rather than running on empty settings. `spark-pulse cluster adopt-settings [--settings F] [--secrets F] [--force]` imports another replica's files explicitly; `--force` needs both files named, refuses a secrets file holding only its scrub note, and merges the imported secrets over the sealed ones (it adds and updates, and never replaces them with an empty or scrubbed file). After a successful import the secrets are scrubbed from the files of the replica that imported, and of every other replica the first time it sees the import is done, but only the values equal to what the database holds: a local value that differs (this replica's own token, never imported) stays in its file and a warning names the keys and points at `adopt-settings` (rewritten 0600 without them, with a `_note`/`_cluster_store_note` saying they live in the cluster store; `database_url` is never taken from `settings.json`), and in HA mode `save_secret` and `delete_secret` remove the key from the local file too. A database that holds cluster rows when no cluster key is configured refuses to start instead of falling back to the files. Environment overrides are process configuration: they keep their precedence on every replica and `GET /api/settings` reports them per replica (`environment.env_overrides`, with `environment.config_store`).
- **Recipes, mods and registries (`library_store.py`, #314).** Custom recipes, custom mods, installed OCI recipes with their sidecars, and `registries.yaml` are rows (`cluster_library_files`, one per file, keyed by kind and path, with a SHA-256); `registries.yaml` is sealed under `config-secrets` because it holds credentials. Each replica's files are a rendering: on taking the lease the leader imports its own files once per kind and makes each directory equal the rows, and a mutation pulls first and pushes after, under a per-kind lock. A file the rows do not hold is moved to `~/.config/spark-pulse/library-pruned/<stamp>/`, never deleted. The OCI collection cache stays per machine.
- **SSH identity and known hosts (`agent/ssh_store.py`).** The bootstrap key pair is one row (`cluster_ssh_identity`), the private half sealed under `ssh-seal`. The public half is always derived from the private key; a private key that does not parse, or a `.pub` that disagrees with it, is refused before anything is sealed. `control_plane_keypair` renders the row to `bootstrap/id_ed25519` (0600 before the first byte, `mkstemp` in the target directory, fsync, atomic replace) and `.pub`; a first HA start on a replica that already has a key file imports that key, because it is the one nodes trust. Host keys are rows (`cluster_known_hosts`, keyed by pattern and algorithm). The existing `known_hosts` file is imported into them once, before any render, and `trust_host_key` merges the file's keys before writing a row, so an install switching to HA keeps what its operator confirmed; a file with keys is never rendered over by an empty table. Every replica renders the file as part of preparing to lead (on acquiring the lease): a failure is logged as an error, and a `ClusterKeyError` (a key this replica cannot open) refuses the lease and shows as `error` in the settings leader block. It merges in any keys its own file holds that the rows lack (confirmations made while it was out of step). `spark-pulse cluster adopt-ca` imports the key and `known_hosts` with the CA, once, and refuses over a different key, checked before the CA moves. A row another replica inserts at the same moment is re-read and counted as a duplicate.
- **MCP confirmations (`mcp_confirm.py`).** The `requestState` is signed with the cluster key's `confirmation` subkey in HA mode (a per-process random key otherwise), so a confirmation minted by one replica verifies on another. Outside HA mode the one-use record is a dict in memory and the table is never touched. In HA mode it is the `mcp_confirm_used` table (SHA-256 of the nonce, expiry), inserted under its primary key: of two replicas spending one confirmation, exactly one insert wins and the other is refused. A row is kept until the state's expiry plus one more window (skew between replicas), and expired rows are swept on write. `mcp_auth._INTERNAL_TOKEN` stays per process on purpose: it authenticates only the in-process call, and deriving it would turn a per-process secret into a permanent bearer credential for `/api/*`.

Tests: `tests/test_config_store.py`, `tests/test_ssh_store.py`, the confirmation cases in `tests/test_mcp_features.py`, and the two-replica cases in `tests/integration/test_shared_state.py` (the `postgres` marker).

## Join without SSH

| System | After a valid token |
|---|---|
| k3s | Automatic. Secure token format `K10<CA hash>::<credentials>`; the joiner fetches the CA with verification off, hashes it, compares, then validates ([token](https://docs.k3s.io/cli/token), [architecture](https://docs.k3s.io/architecture)). |
| kubeadm | CA pinned with `--discovery-token-ca-cert-hash`; the unsafe skip "weakens the kubeadm security model" ([join](https://kubernetes.io/docs/reference/setup-tools/kubeadm/kubeadm-join/)). The kubelet CSR is auto-approved by RBAC for the bootstrappers group ([TLS bootstrapping](https://kubernetes.io/docs/reference/access-authn-authz/kubelet-tls-bootstrapping/), [tokens](https://kubernetes.io/docs/reference/access-authn-authz/bootstrap-tokens/)). |
| Teleport | Automatic; ephemeral tokens with a `--ca-pin` *(unverified)* ([join methods](https://goteleport.com/docs/ver/20.x/reference/deployment/join-methods/), from a search summary, not fetched). |
| Tailscale | Device approval is a tailnet setting; unapproved devices "cannot send or receive traffic"; keys may be pre-approved ([device approval](https://tailscale.com/kb/1099/device-approval)). |
| Nomad | By ACL token policy ([client](https://developer.hashicorp.com/nomad/docs/configuration/client)). |

Mainstream clusters admit automatically because the token is the administrator's authorisation on machines the administrator provisions. Here the SSH flow authenticates the operator in the same dialog that mints the token, so the redeemer is the machine just chosen. A join command changes that: the token travels through a terminal, shell history, chat or a CI log, and whoever redeems it first from any machine that reaches the port becomes a node that can receive deploys, rank zero carrying the HF token. Single use, ten minutes and a name binding shrink the window without authenticating the machine, and the hardware fingerprint detects only a later change, so the first enrolment is trust on first use.

Chosen: **approval by default, per-token opt-out** (Tailscale's shape), over admit-on-token and always-approve.

- Redeeming creates the ledger row in a new state `awaiting_approval`. The agent gets a certificate (it needs an identity to hold a session) but `authorize` refuses commands and the `Welcome` for any state but `accepted`, and the node cannot be a placement target. The node page shows the token's name against the reported hostname, source address, architecture, fingerprint, facts, token id and time, with Admit and Deny. A `preapproved` token (single use, shorter TTL, name-bound) goes straight to `accepted`.
- **Every mTLS surface checks the ledger state, not only `authorize`.** An `awaiting_approval` node is refused on: the agent session (`Welcome` and commands); the image registry, pull and push, including the relay (`PullImage.relay`); any bundle or file endpoint it could fetch with its certificate; and `Renew`, which neither refuses outright nor extends the certificate of a node that is not `accepted` (it answers the current identity unchanged, so an unapproved node's certificate lapses). Placement skips it. Each is a test in #282.
- The CA hash is the SHA-256 of the CA's SPKI, as kubeadm computes it, so it survives re-issuing the certificate with the same key. The joiner fetches the CA with verification off, hashes it, compares, re-handshakes verifying against it, then redeems. There is no skip-verification flag.
- **The download is the weak link**: the agent binary and the bundle are fetched before the node trusts the CA. They are public and carry no secret, and are trusted only by SHA-256: the printed command carries the digest of the binary for each architecture and of each bundle, and the binary (`spark-pulse-agent install --join`, which replaced the join script in #359) holds the bundle to it.
- Fingerprint semantics are unchanged; a reimaged node is still denied. Token minting stays excluded from MCP; tokens have a ceiling TTL (about an hour) and active ones are listed. The SSH flow keeps "token is admitted", the operator having authenticated it, as the documented difference.

## Dedicated control nodes: `schedulable` and `agent: off`

k3s documents these as two ideas. The server idiom `--node-taint CriticalAddonsOnly=true:NoExecute` is described only in community posts, not in the CLI reference, which says "Registering kubelet with set of taints" ([server CLI](https://docs.k3s.io/cli/server), [community post](https://slack-archive.rancher.com/t/12078388/hey-all-how-do-you-taint-control-plane-nodes-for-an-embeded-)). `--disable-agent` is *Running Agentless Servers (experimental)*: no kubelet, runtime or CNI, no Node resource, no pods ([advanced](https://docs.k3s.io/advanced)). Kubernetes' own dedicated-control-node mechanism is a `NoSchedule` taint ([taints and tolerations](https://kubernetes.io/docs/concepts/scheduling-eviction/taint-and-toleration/), not fetched). So a taint is a node that exists and is unschedulable, and agentless is no node at all. Ours: `schedulable=false` is the taint (the row exists, the agent can serve registry, cache and doctor, and no engine is placed) and `agent: off` is the agentless case.

## Failure matrix

| Failure | What happens | Bound |
|---|---|---|
| Leader paused past the TTL | A standby takes the lease at term N+1. The woken leader's `is_leader()` is false at its next check; commands it still sends carry N and are refused by every agent that has seen N+1. | Agents not yet contacted, and a pause between check and write. Persisted high-water; the first sweep contacts all agents. |
| Leader crashes | The lease lapses within 15 s, a standby acquires, agents redial, the reconciler picks up in-flight deploys. | Streams drop; in-flight commands fail definitely. Graceful stop releases at once. |
| PostgreSQL unavailable | The leader self-fences within 10 s and closes agent streams; standbys cannot acquire. The control plane is down; running engines are untouched. | Fail-stop is correct. The database is the single point of failure: sync-replicated or managed. |
| PostgreSQL restored or failed over to an older state | The term can regress and agents refuse it. | The term floor and the refusal-driven bump re-converge. Test: roll the row back. |
| Leader cannot reach the database but reaches agents | As above: it fences itself. | Safety over availability. |
| Standby cannot reach the database or leader | Serves the SPA and health, proxies answer 503 `Retry-After`, never acquires. | `/health?role=leader` for the balancer. |
| Agents reach only a standby | `NotLeader` and no route to the leader; nodes show unreachable. No split brain. | A control plane that cannot reach its nodes does nothing wrong. A second route in the endpoint list; a UI alert. |
| Agent session lands on a standby | `NotLeader`, redial. | Jittered backoff. |
| Browser lands on a standby | Proxied, same result. | Header signing; Origin and CSRF on the leader. |
| A login or consent splits across replicas | Proxied to the leader (#285), and the state is in the database (#286): `auth_pending` and `oauth_pending`. A leader change between the halves loses nothing. | None. |
| An MCP task is running when the leader changes | `mcp_tasks` is a table with the owner term; the new leader marks a lower term's `working` tasks `failed: control plane restarted`. | The follower and its streams live on the old leader. |
| Two replicas believe they lead | Prevented by the conditional `UPDATE` on the database clock. Equal terms are accepted by agents, so the term is unique per acquisition and the holder id is in every command. | Test: contenders under threads. |
| Old leader's agent port stays open | An agent keeps its session until the stream drops. | Close all agent streams on fence; agents redial on any `STALE_EPOCH`. |
| An agent restarts while a zombie lives | The persisted high-water (#319) refuses the zombie's lower term. | Bounded by the first contact of the new leader. |
| The leader's VM is frozen or suspended past the TTL | `CLOCK_MONOTONIC` would not have counted the freeze; `CLOCK_BOOTTIME` does, so `is_leader()` is false on wake. The first command after the gap re-checks the lease row. Another replica already holds term N+1 and agents refuse N. | A freeze between the re-check and the socket write. |
| A replica restarts quickly with the same host and pid | The holder id carries a fresh nonce, so it cannot renew the old lease; it waits for the lapse or the release and takes a higher term. | None. |
| Cluster key lost or mismatched | The replica refuses to start in database mode; proxy headers fail verification. | Fail closed. |
| Upgrade skew | Replica and schema version disagree. | An older replica waits, polling, and does not start; only the lease holder migrates. |

## What #285 and #286 implement

`spark_pulse/leader_proxy.py` holds two ASGI middlewares. `ProxySignature` is outermost on every replica and refuses a request that carries `X-Spark-Pulse-Proxy` without a valid signature (and every such request on a process with no cluster key). `LeaderProxy` sits inside `CsrfMiddleware` and, only when this process is in HA mode and not the leader, forwards `/api`, `/sse`, `/mcp`, `/oauth`, `/auth` and `/agent/` to `leader_hint()["leader"]`, the URL read from the lease row at the last tick. The hop is signed as described in [communication](communication.md#the-web-port-on-a-standby). `/agent/` is proxied as a prefix (the agent binary and bundle downloads live under it), although the agent session is gRPC and is not. The signature also covers the scheme, host and client the standby saw (`X-Forwarded-Proto`, `-Host`, `-For`, which the standby sets from its own request and never from the client's), and once it verifies, the leader runs the request with that scheme, host and client, so an OIDC `redirect_uri`, an OAuth issuer and a CSRF check match a direct request. A verified request that reaches a process that is not the leader, or one genuinely signed for another leader or term (the audience travels in the header and is read only after the MAC holds), is answered `503` with `Retry-After`, not `403`. The standby waits 30 seconds for the leader's response headers (then `503`), stops waiting when the client leaves, and streams with no read timeout afterwards. The request-body cap is 64 MiB; the largest `/api` upload (a recipe YAML or mod stub under `/api/custom-files/`) is kilobytes, so no route can reach it. A client's `X-Spark-Pulse-Internal` and `-Principal` headers are removed on the hop.

Load balancer health check: `GET /health` answers 200 on every replica with a `role`; `GET /health?role=leader` answers 503 on a standby, for a balancer that must send agent-facing traffic to the leader only. A balancer for the web port may use either, since standbys proxy.

The state moved into the database, in every mode (SQLite included, one code path): `oauth_pending` (SHA-256 of the request id, the session's digest, the payload, expiry), `auth_pending` (SHA-256 of the OIDC `state`, its nonce, the return path, expiry) and `mcp_tasks` (id, subject, status, result, error, owner term). Expired rows are swept on write (at most every 30 seconds; a take refuses an expired row itself), each pending table holds at most 1000 live rows (past that a new login or consent is refused `429` with `Retry-After`, and a live row is never evicted; `/auth/login` and `/oauth/authorize` are also limited per address), and taking a pending row is one `DELETE ... RETURNING` (a `SELECT` and a `DELETE` whose row count must be one, on SQLite older than 3.35), so of two replicas answering the same consent or callback exactly one wins. Task rows are swept at most once a minute and a read hides an expired one itself; the task functions run the database work in a thread, never on the event loop. A task's final write is retried with the result intact on a database error, watchers are told whether or not it landed, and only a result the database refuses as a value (serialisation, data errors) ends the task as `failed`. A task records the term it was started under; on taking the lease the new leader runs `mcp_tasks.fail_stale(term)` as an on-acquire step, (a task whose follower is alive on that same process is re-stamped with the new term and runs on), so a client polling a task whose follower died gets `failed` with *control plane restarted*, never `working` for ever. A late write from a deposed follower cannot overwrite a terminal state, and watchers are told the stored state, not the follower's. What stays in memory is what cannot be stored: the asyncio follower of a task and the queues of the `subscriptions/listen` streams, both on the process that serves the stream, which the proxy keeps on the leader. The tests are `tests/test_leader_proxy.py`, the standby cases of `test_security_boundaries.py` and `test_mcp.py`, and the two-replica cases in `tests/integration/test_standby_proxy.py` (the `postgres` marker).

## What this decides for the other issues of #274

- **#280**: what remains after #319 is the `cluster_id` comparison on the Rust side and the term floor: the servicer already reads `Hello.known_epoch`, and it must feed the lease's `:floor` (and a capped jump) rather than only refusing.
- **#281**: the endpoint list from a verified `Welcome` only, `NotLeader` hints not persisted until a `Welcome` succeeds, the epoch high-water in the same identity write, the term in the standby's reply.
- **#282**: `awaiting_approval` and a `preapproved` flag rather than reusing `PENDING`; `authorize` refuses that state; the SPKI hash in the token; no skip flag; the script pinned by the bundle sha256; every mTLS surface checks ledger state (below); join downloads proxied by standbys.
- **#283**: the HKDF proxy subkey; signing on the leader only; per-replica listener certificates; database-backed settings, secrets, content files, SSH identity and known hosts (opened as an issue if not within #283).
- **#284**: the lease mechanism and timings above, the floor applied on renew, a holder id unique per process start with a term bump on every start, `CLOCK_BOOTTIME` and the re-check after a gap, SQLAlchemy expressions per dialect with the dialect-compile test covering `control_lease`, a database clock throughout, close streams on fence, a PostgreSQL CI job and a term-regression test. SQLite takes the lease at start and a second process on the file refuses; `--workers N>1` is refused.
- **#285**: the proxied set includes `/oauth`, `/auth` and the agent binary and bundle downloads; gRPC is never proxied (a standby answers `NotLeader`); `/.well-known` publishes the public issuer; an `https://` advertise URL; availability, not read scale.
- **#286**: `auth._pending_states` and `_return_to` became `auth_pending`, `oauth._pending` became `oauth_pending` and the MCP task store became `mcp_tasks`. See *What #285 and #286 implement*.
- **#288**: a registry on one node is another singleton; `registry.host: control` in HA means the leader's machine, which moves, so HA defaults it to `off` or a named node.
- **#277, #279**: `schedulable=false` and `agent: off` as above.
- **#290** (docs): the PostgreSQL requirement and synchronous replication, SQLite never on shared storage, upgrade order (standbys first, leader last, the API additive across a minor version, because a standby serves its own UI), the balancer health check, cluster key backup, the database as the single point of failure, and this matrix. It also replaces the "no leader election" fencing text in [the agent page](agent.md) and in [the cluster agent plan](../design/cluster-agent-plan.md).
- **#291** (tests): PgBouncer in transaction mode against the lease, a lease rollback, an agent restart beside a zombie, a login split across replicas.

## Repairing a damaged term

When the stored `control.term` is not a non-negative integer, the control plane still starts with the agent layer disabled: every node goes quiet, the shell shows a banner with the reason, and `GET /api/config` reports `agent_layer: {available: false, error}`. A damaged value is never read as zero, because a reset would hand out terms the agents have already seen. Repair in this order:

1. **Repair the control plane's term first.** Stop the control plane and back up the control database (copy `~/.config/spark-pulse/spark-pulse.db`, or `pg_dump` for PostgreSQL). Read the `meta` row with key `control.term`, then set its `value` to a non-negative integer at or above the highest epoch any agent has seen *(unverified: where an agent's mark can be read on a node)*; `0` is safe only when no agent has ever held a term. Start the control plane again.
2. **Only if an agent then refuses the control plane's epoch**, run `spark-pulse-agent --reset-epoch` on that node. It leaves the marker that lets the running agent lower its mark; do not run it on every node first.

Both steps are exercised by unit tests on the control plane and the agent, not yet end to end on a cluster *(unverified)*.

## Unverified claims

Each is marked *(unverified)* where it is made and is to be checked by the issue that depends on it: WAL's shared-memory requirement (database section); orphaned advisory-lock sessions and TCP keepalive (the advisory-lock section); browser handling of a 307 on POST (standbys); LiteFS' Consul dependency; and the Teleport row, taken from a search summary. The k3s taint idiom and the Kubernetes taints page were not fetched and say so where they are cited.
