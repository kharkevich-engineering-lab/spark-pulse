# How nodes and the control plane talk

This page is the wire view: who dials whom, on which port, and what travels. The agent itself is described in [The node agent](agent.md), and the choices behind HA in [Control-plane topologies and HA](control-plane-ha.md).

## One rule

Every agent stream is dialled by the agent. The control plane never opens an agent connection to a node. A node needs outbound access to the control plane for its agent.

Commands still go from the control plane to the node. They ride the stream the agent opened.

### Inbound to a node

The one inbound path is SSH on port 22 from the control plane. It is used for:

- SSH bootstrap of a node;
- model replication by `rsync`, only when `models.replicate_via` is `rsync` or an agent predates the pull (the default path goes through the agents, below);
- a doctor repair on a peer that the helper cannot carry, and the doctor's identity and reachability checks.

A node that joined without SSH needs port 22 open only for the rsync fallback and for SSH-based doctor repairs. Every other doctor read goes through the agent (`Diagnose`), and a repair goes through the helper first.

## Ports and services

| Port | Service | Security | Open |
|---|---|---|---|
| 8110 | `NodeSession.Session`, a bidirectional stream. `Enrollment.Renew` is served here too. | mTLS. The client certificate must be signed by the cluster CA (`require_client_auth=True`). | Always. |
| 8111 | `Enrollment.Enroll` and `GetTrustBundle` | Server TLS only. A joining node has no certificate yet. | Only for an install window, or while a join token lives. |
| web port | The UI and API, plus `/agent/bin` and `/agent/bundle` for joining | HTTP(S) | Always. |

There are two gRPC ports because one Python listener cannot both require a client certificate and accept a node that has none. The definitions are in `spark_pulse/agent/agent.proto`, the servers in `spark_pulse/agent/server.py`.

## Single control plane

```mermaid
flowchart LR
  subgraph CP["Control plane host"]
    API["API and UI"]
    DB[("Database")]
    REG["Image registry"]
    LA["Loopback agent"]
    G["gRPC 8110 and 8111"]
    API --> DB
    API --> G
    LA -->|"dials 127.0.0.1"| G
  end
  P1["Peer agent"] -->|"dials 8110"| G
  P2["Peer agent"] -->|"dials 8110"| G
  P1 -.->|"pulls via 127.0.0.1:5000 relay"| REG
```

The control node's own agent is not special. `service_for` has no local branch, so the control plane reaches its own machine over loopback exactly as it reaches a peer.

### Control-only

With `control_plane.agent: off` (`spark-pulse start --control-only`, #336) the control machine runs no agent.

- There is no loopback agent and no control node row.
- There is no image registry. Nodes pull from upstream.
- Every GPU node is an agent-only peer dialling 8110.

```mermaid
flowchart LR
  subgraph CP["Control machine, no agent"]
    API["API and UI"]
    DB[("Database")]
    G["gRPC 8110 and 8111"]
    API --> DB
    API --> G
  end
  A["Node A agent"] -->|"dials 8110"| G
  B["Node B agent"] -->|"dials 8110"| G
```

## What travels on the stream

The stream is `NodeSession.Session`. Both sides send a oneof.

| Direction | Message | Carries |
|---|---|---|
| up | `Hello` | `node_id`, agent version, `NodeFacts`, `known_epoch` |
| down | `Welcome` | cluster id, the current epoch, the control endpoints, outbound-check settings |
| down | `Command` | `command_id`, `epoch`, an optional timeout, and one `op` |
| down | `Cancel` | `command_id` and `epoch` |
| up | `CommandResult` | the outcome for a `command_id`, or a `CommandFailure` |
| up | `Progress` | image pull or snapshot download progress for a running command |
| up | `Heartbeat` | a sequence number and fresh `NodeFacts`, every 5 seconds |
| down | `NotLeader` | a standby's answer, see HA below |

The ops are the whole execution surface: containers, images, snapshots and their transfer, stats, host events, node checks (`CheckNode`, `Diagnose`), cache, memory compaction, fabric, outbound checks, agent self-update and the helper relay. None is a command line: `RunHostProbe`, which was, is removed and its number reserved. A failure is a `CommandResult` value, never a gRPC status, because a shutting-down server also returns `UNAVAILABLE`.

The session starts with a `Hello`. The server refuses a certificate that names one node when the `Hello` claims another, and refuses a node the ledger does not accept.

## Lifecycle

```mermaid
sequenceDiagram
  participant A as Agent
  participant E as Enrollment 8111
  participant S as Session 8110
  A->>E: GetTrustBundle (unverified channel)
  E-->>A: CA bundle
  Note over A: check the SPKI pin, then trust the CA
  A->>E: Enroll(token, CSR, facts)
  E-->>A: Identity (certificate, epoch)
  A->>S: Session opens over mTLS, Hello(known_epoch)
  S-->>A: Welcome(epoch, endpoints)
  loop every 5 s
    A->>S: Heartbeat(facts)
  end
  S->>A: Command(epoch, op)
  A-->>S: Progress, CommandResult
  Note over A: at 50 to 80 percent of the certificate life
  A->>S: Renew(CSR)
  S-->>A: Identity (new certificate)
```

- **Enrol.** The agent checks the CA against a pin before it sends the token. A node installed over SSH is handed the bundle and the pin. A node that joins without SSH fetches the bundle with `GetTrustBundle` and checks it against the pin inside its join token.
- **Session.** The agent dials, sends `Hello`, and acts only after a `Welcome`. A `Welcome` older than the epoch the agent holds ends the session.
- **Renew.** Renewal runs on the mTLS channel, at a random point between 50 and 80 percent of the certificate's life. Each dial rebuilds the channel from the identity on disk, so a renewed certificate is used on the next connection.
- **Reconnect.** A dropped stream is redialled with a back-off from 1 second to 15 seconds, jittered by 0.5x to 1.5x. A refusal because of the epoch or the cluster holds the slowest back-off.

## Fencing by epoch

Every `Command` and `Cancel` carries an epoch. The agent keeps the highest it has seen, on disk, and:

- refuses a command with a lower epoch as `StaleEpochError`;
- raises its mark on a higher one, and refuses the command if it cannot write the mark down;
- reports its mark as `Hello.known_epoch`.

On a single control plane the epoch is a persisted term. In HA it is the lease term. A control plane that sees a `known_epoch` above its own, from a node it accepts, raises its term above it. A node it does not accept is refused, and `spark-pulse-agent --reset-epoch` clears the mark.

## What is not on gRPC

| What | How |
|---|---|
| Bootstrap by SSH | The control plane logs in with its own key, uploads the agent and runs `spark-pulse-agent install` (and `install-helper` under `sudo`). After that the agent channel never uses SSH. |
| Model replication | A pull: the destination's agent reads each file from the source's agent over mutual TLS with a one-use ticket, on the fabric address the two share when there is one ([measured](model-transfer.md)). `rsync` over SSH with the control plane's key remains the fallback; `transfer_route` picks its address: a node's verified fabric address if it answers on port 22, else the registered address. |
| Images | An HTTP pull from the control node's registry. The agent opens `127.0.0.1:5000` as a relay for the length of the pull, because Docker trusts plain HTTP on loopback only. |
| Privileged actions | The agent talks to a root helper over a local Unix socket, one per unit. The control plane never reaches the helper; it asks the agent with `InvokeHelper`. |
| Joining without SSH | A public agent binary and bundle from the web port, then `GetTrustBundle` and `Enroll` on 8111. |

### Joining without SSH

`POST /api/nodes/join-tokens` mints a token of the form `sp-join-v1.<ca_pin>.<secret>`. It is single use, and the pin travels inside it. The operator runs the printed command on the node.

1. The command picks the binary for `uname -m`, fetches it from `/agent/bin`, checks its SHA-256 and runs `spark-pulse-agent install --join … --token-stdin`, which fetches the bundle from `/agent/bundle` and checks its SHA-256 against the command. There is no install script.
2. The token is pasted at the agent's prompt, never on a command line, because an argument is readable through `ps`. The agent fetches the CA bundle over 8111 and checks it against the pin.
3. Only then does it send the token with `Enroll`. The token never touches the web port. The installer then lays out the release, writes the user unit and the sudoers drop-ins it was asked for, installs the helper with `--helper`, and starts the unit.
4. The node's certificate is issued, but its session and `Renew` are refused until an operator admits it, unless the token was preapproved.

A node that already holds an identity is asked first: `spark-pulse-agent --check-identity` sends, on the session port, a `Hello` with `probe` set, which the control plane answers without attaching, so it never displaces a live session. The answer is `accepted`, `awaiting`, `denied`, `unknown`, `expired`, `none` or `unreachable`. The installer keeps an accepted or awaiting identity and moves aside a denied, unknown or expired one before it enrols again.

## High availability

HA runs several control-plane replicas on one shared database. Exactly one holds the leader lease and owns the agent streams and every background loop. The others stand by.

```mermaid
flowchart TB
  subgraph R["Replicas"]
    L["Replica 1, leader"]
    S1["Replica 2, standby"]
    S2["Replica 3, standby"]
  end
  DB[("Shared database, control_lease row")]
  L <-->|"renews every 3 s"| DB
  S1 -.->|"tries to acquire"| DB
  S2 -.->|"tries to acquire"| DB
  N1["Agent with endpoint list"] -->|"8110"| L
  N2["Agent with endpoint list"] -->|"8110"| L
  N2 -.->|"may dial a standby first"| S1
```

- The lease is one row: holder, URL, term, expiry and the holder's agent port. Every comparison uses the database clock.
- The TTL is 15 seconds and the leader renews every 3. A leader that has not renewed for 10 seconds, by its own monotonic clock, stops believing it leads and closes its agent streams.
- Each agent keeps a list of control endpoints. `Welcome.endpoints` fills it, and an address is stored only after a verified `Welcome`. The operator's `--control` targets are kept apart.
- In HA the lease is taken before the node registry, the agent runtime or mDNS. Only the leader announces itself on mDNS; a standby never does.
- A plain load balancer in front of 8110 is enough.
- HA replicas run no local agent. A GPU machine on a replica's host runs a normal agent.

### The web port on a standby

The same load balancer may send a browser, an MCP client or `curl` to any replica. A standby serves what needs no hub (`/health`, `/version`, `/assets/*`, `/.well-known/*` and the single-page app) and reverse-proxies the rest to the leader's URL from the lease row: `/api/*`, `/sse/*`, `/mcp`, `/oauth/*`, `/auth/*` and the agent binary and bundle under `/agent/`. The agent session is gRPC and is never proxied: a standby answers `NotLeader`.

```mermaid
sequenceDiagram
  participant B as Browser or MCP client
  participant S as Standby
  participant L as Leader
  B->>S: GET /api/nodes (Host, Origin, Cookie)
  S->>S: CSRF check, then sign
  S->>L: same request + X-Spark-Pulse-Proxy
  L->>L: verify, CSRF and auth again
  L-->>S: response, streamed
  S-->>B: same status, headers, body
```

The hop carries `X-Spark-Pulse-Proxy: v1.<timestamp>.<nonce>.<audience>.<mac>`. The MAC is HMAC-SHA256 under the cluster key's `proxy-mac` subkey over the method, the path and query exactly as sent to the leader (the standby builds the request first and signs what the client library will put on the wire), the forwarded scheme, host and client, the leader it is for (its holder id and term, so a header replayed to a later leader fails), the timestamp (whole seconds), the nonce and the SHA-256 of the body. A replica accepts it within 30 seconds of its clock, once per nonce (the nonce cache is per process and drops entries as they lapse), and recomputes the body digest from what it received. A request that carries the header without a valid proof is refused `403` on every replica, and a signed request is never proxied a second time. The client's `Host`, `Origin`, `Cookie` and `Authorization` pass through, so the leader's CSRF and sign-in checks decide as they would have had the request arrived there (and it takes the scheme, host and client from the signed forwarded values); the standby also refuses a foreign `Origin` itself. Streams (SSE, Streamable HTTP) are forwarded as they arrive and closed when the client leaves; when the leader goes, the stream ends and the client reconnects to whoever leads next.

With no leader known, or when the only candidate is this process, the answer is `503` with `Retry-After`; a leader that does not answer is `502`. Standbys give availability, not read scale: every request lands on the leader.

### A standby names the leader

```mermaid
sequenceDiagram
  participant A as Agent
  participant S as Standby
  participant L as Leader
  A->>S: Session opens over mTLS, Hello
  S-->>A: NotLeader(leader, endpoints, term)
  Note over A: ignore a hint older than the held term
  A->>L: Session opens over mTLS, Hello
  L-->>A: Welcome(term, endpoints)
  Note over A: store the endpoints
  loop
    A->>L: Heartbeat
  end
```

The standby checks the certificate, reads the `Hello`, and names the leader. It attaches nothing and runs no hub. The `leader` it names is the leader's own agent address, taken from the lease row, not its web URL.

The agent follows the hint at once and keeps its back-off. Only the first few hints since the last `Welcome` are prompt, so two replicas that name each other cannot cause a dial storm. A hint with a term older than the agent's own counts as a failed dial. For `Enroll` and `Renew`, a standby answers `FAILED_PRECONDITION`, `not the leader`, with the hint in the trailing metadata.

A standby that cannot tell who leads answers `UNAVAILABLE`, and the agent redials.

### Failover

```mermaid
sequenceDiagram
  participant L1 as Old leader
  participant DB as Database
  participant L2 as New leader
  participant A as Agent
  L1--xDB: renewals stop
  Note over L1: self-fences at 10 s, closes streams
  L2->>DB: acquire after expiry, term + 1
  A->>L2: redial, Hello(known_epoch = old term)
  L2-->>A: Welcome(new term)
  L2->>A: Command(epoch = new term)
  L1->>A: Command(epoch = old term)
  A-->>L1: StaleEpochError
```

1. The old leader stops renewing, or stalls. The lease expires.
2. A standby takes the row. The new term is the greater of the stored term and the highest `known_epoch` an agent reported, plus one. A restarted process always gets a new term, because its holder id is new.
3. The new leader runs its start-up pass: migrate the schema, reload the ledger, adopt the term, then start the loops.
4. Agents redial, learn the new term from the `Welcome`, and from then on refuse any command with an older epoch. An old leader that wakes up cannot act on a node.
5. Record writes are fenced too. Each write to a run record checks the lease row for this holder and term, inside the same transaction. A leader that paused past its TTL fails with `NotLeader` instead of committing.

### Failure modes on the leader

- **Contended lease row.** A busy row fails only that write with `WriteContended`. The API answers 503 with `Retry-After`. A record write on a deploy thread retries three times with back-off. The reconciler skips that record until its next sweep.
- **Lost lease.** A fenced write, or a command sent after the hub's gate has closed, raises `NotLeader`. That stops the deploy thread and ends the reconciler's sweep.
- **Stuck runs.** A pulling or starting record carries `progress_at`, stamped by each start phase. Only the leader settles one with no progress for 120 seconds (plus the memory-gate wait) as an error.

## Where to look

| Question | File |
|---|---|
| The protocol | `spark_pulse/agent/agent.proto` |
| The listeners | `spark_pulse/agent/server.py` |
| Session and enrolment handlers | `spark_pulse/agent/servicer.py` |
| The agent's dial loop and endpoint book | `agent/src/session.rs`, `agent/src/endpoints.rs` |
| The lease and the write fence | `spark_pulse/tools/leadership.py` |
| Joining without SSH | `spark_pulse/agent/join.py`, `agent/src/install.rs`, `spark_pulse/routers/agent_public.py` |
| The node-local checks | `agent/src/executor/checks/` |
| The helper relay | `agent/src/executor/helper.rs`, `spark_pulse/tools/helper.py` |
| The peer pull | `agent/src/executor/serve.rs`, `agent/src/executor/peer.rs`, `spark_pulse/tools/snapshot_ticket.py` |
