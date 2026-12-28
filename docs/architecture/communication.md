---
title: How nodes and the control plane talk
description: Who dials whom, on which port, what travels on the stream, how an agent enrolls and renews, and what does not use gRPC.
---

This page is the wire view. The agent itself is in [The node agent](agent.md), and several control planes are in [HA](control-plane-ha.md).

## One rule

The agent dials the control plane. The control plane never opens a connection to an agent. A node needs outbound access to the control plane, and commands still travel from the control plane to the node, on the stream the agent opened.

The one inbound path to a node is SSH on port 22 from the control plane. It is used for:

- the SSH bootstrap of a node;
- model replication by `rsync`, only when `models.replicate_via` is `rsync` or an agent predates the pull;
- a doctor repair on a peer that the helper cannot carry, and the doctor's identity and reachability checks.

A node that joined without SSH needs port 22 only for those last two. Every other doctor read goes through the agent (`Diagnose`), and a repair goes through the helper first.

## Ports

| Port | Service | Security | Open |
|---|---|---|---|
| 8110 | `NodeSession.Session`, a bidirectional stream. `Enrollment.Renew` is served here too. | mTLS: the client certificate must be signed by the cluster CA. | Always. |
| 8111 | `Enrollment.Enroll` and `GetTrustBundle` | Server TLS only, because a joining node has no certificate yet. | During an install window, or while a join token lives. |
| web port (8100) | The app and API, and `/agent/bin` and `/agent/bundle` for joining | HTTP(S) | Always. |

Two gRPC ports, because one listener cannot both require a client certificate and accept a node that has none. The protocol is `spark_pulse/agent/agent.proto`, the servers are `spark_pulse/agent/server.py`.

## One control plane

```mermaid
flowchart TD
  subgraph CP["Control plane host"]
    API["API and app"]
    DB[("database")]
    REG["image registry"]
    LA["its own agent"]
    G["gRPC 8110, 8111"]
    API --> DB
    API --> G
    LA -->|"dials 127.0.0.1"| G
  end
  P1["peer agent"] -->|"dials 8110"| G
  P2["peer agent"] -->|"dials 8110"| G
```

The control node's own agent is not special. `service_for` has no local branch, so the control plane reaches its own machine over loopback exactly as it reaches a peer.

With `control_plane.agent: off` (`spark-pulse start --control-only`) the control machine runs no agent. There is no loopback agent, no control node row and no image registry, so nodes pull from upstream, and every GPU node is an agent-only peer dialing 8110.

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
| down | `NotLeader` | a standby's answer ([HA](control-plane-ha.md#a-standby-names-the-leader)) |

The operations are the whole execution surface, listed in [The node agent](agent.md#what-it-can-be-asked). None is a command line. A failure is a `CommandResult`, never a gRPC status. The server refuses a certificate that names one node when the `Hello` claims another, and refuses a node the ledger does not accept.

## Enrollment and renewal

```mermaid
sequenceDiagram
  participant A as Agent
  participant E as Enrollment 8111
  participant S as Session 8110
  A->>E: GetTrustBundle
  E-->>A: CA bundle
  Note over A: check the pin, then trust the CA
  A->>E: Enroll(token, CSR, facts)
  E-->>A: Identity
  A->>S: Session over mTLS, Hello
  S-->>A: Welcome(epoch, endpoints)
  loop every 5 s
    A->>S: Heartbeat(facts)
  end
  S->>A: Command(epoch, op)
  A-->>S: Progress, CommandResult
  Note over A: at 50 to 80 percent of the certificate life
  A->>S: Renew(CSR)
  S-->>A: Identity
```

- **Enroll.** The agent checks the CA against a pin before it sends the token. A node installed over SSH is handed the bundle and the pin. A node that joins without SSH fetches the bundle with `GetTrustBundle` and checks it against the pin inside its join token.
- **Session.** The agent dials, sends `Hello`, and acts only after a `Welcome`. A `Welcome` older than the epoch the agent holds ends the session ([fencing](agent.md#fencing)).
- **Renew.** Renewal runs on the mTLS channel at a random point between 50 and 80 percent of the certificate's life. Each dial builds the channel from the identity on disk, so a renewed certificate is used on the next connection.
- **Reconnect.** A dropped stream is redialed with a back-off from 1 to 15 seconds, jittered by 0.5 to 1.5 times. A refusal because of the epoch or the cluster holds the slowest back-off.

## What is not on gRPC

| What | How |
|---|---|
| Bootstrap by SSH | The control plane logs in with its own key, uploads the agent and runs `spark-pulse-agent install` (and `install-helper` under `sudo`). After that the agent channel never uses SSH. |
| Model replication | A pull: the destination's agent reads each file from the source's agent over mTLS with a one-use ticket, on the fabric address the two share when there is one. `rsync` over SSH with the control plane's key is the fallback ([Model transfer](model-transfer.md)). |
| Images | An HTTP pull from the control node's registry. The agent opens `127.0.0.1:5000` as a relay for the length of the pull, because Docker trusts plain HTTP on loopback only. |
| Privileged actions | The agent talks to a root helper over a local Unix socket, one per unit. The control plane never reaches the helper; it asks the agent with `InvokeHelper`. |
| Joining without SSH | A public agent binary and bundle from the web port, then `GetTrustBundle` and `Enroll` on 8111. |

## Joining without SSH

`POST /api/nodes/join-tokens` mints a token of the form `sp-join-v1.<ca_pin>.<secret>`. It is single use, and the pin travels inside it. The operator runs the printed command on the node.

1. The command picks the binary for `uname -m`, fetches it from `/agent/bin`, checks its SHA-256 and runs `spark-pulse-agent install --join … --token-stdin`. That fetches the bundle from `/agent/bundle` and checks its SHA-256 against the command.
2. The token is entered at the agent's prompt, never on a command line, because an argument is readable through `ps`. The agent fetches the CA bundle over 8111 and checks it against the pin.
3. Only then does it send the token with `Enroll`. The token never touches the web port. The installer lays out the release, writes the user unit and the sudoers drop-ins it was asked for, installs the helper with `--helper`, and starts the unit.
4. The node's certificate is issued, but its session and `Renew` are refused until an operator admits it, unless the token was preapproved.

A node that already holds an identity is asked first. `spark-pulse-agent --check-identity` sends a `Hello` with `probe` set on the session port. The control plane answers it without attaching, so it never displaces a live session, with `accepted`, `awaiting`, `denied`, `unknown`, `expired`, `none` or `unreachable`. The installer keeps an accepted or awaiting identity and moves aside a denied, unknown or expired one before it enrolls again.

## Where to look

| Question | File |
|---|---|
| The protocol | `spark_pulse/agent/agent.proto` |
| The listeners | `spark_pulse/agent/server.py` |
| Session and enrollment handlers | `spark_pulse/agent/servicer.py` |
| The agent's dial loop and endpoint book | `agent/src/session.rs`, `agent/src/endpoints.rs` |
| Joining without SSH | `spark_pulse/agent/join.py`, `agent/src/install.rs`, `spark_pulse/routers/agent_public.py` |
| The node-local checks | `agent/src/executor/checks/` |
| The helper relay | `agent/src/executor/helper.rs`, `spark_pulse/tools/helper.py` |
| The peer pull | `agent/src/executor/serve.rs`, `agent/src/executor/peer.rs`, `spark_pulse/tools/snapshot_ticket.py` |
