---
title: Topologies
description: Choose between one machine, a control plane with agent-only nodes, and several control planes on PostgreSQL.
---

There are three ways to run Spark Pulse. They share one agent protocol, so moving between them changes where the control plane runs and nothing about the nodes.

## A single box

The default. One process, one SQLite database, and an agent for the machine it runs on, reached over loopback like any other node.

```mermaid
flowchart LR
  B["Browser"] --> CP
  subgraph CP["One machine"]
    API["Control plane"] --> DB[("SQLite")]
    API --> A["Its own agent"]
    A --> E["Engines"]
  end
```

```bash
spark-pulse install        # same as --role both
```

The web port listens on loopback until you say otherwise. To open the UI from another machine, see [Security](security.md#who-can-reach-it).

Pick it for one machine, or a pair where one of them also hosts the control plane. Nothing else to set up. The control plane is down when this machine is; running engines are not.

## A control plane plus agent-only nodes

The control plane runs on a machine that has no GPU, or one you want to keep clear of runs. Every GPU node runs only an agent and [joins](joining.md) with a token.

```mermaid
flowchart LR
  B["Browser"] --> CP
  subgraph CP["Control machine, no agent"]
    API["Control plane"] --> DB[("SQLite or PostgreSQL")]
  end
  A["spark-a agent"] -->|"dials 8110"| CP
  C["spark-b agent"] -->|"dials 8110"| CP
```

```bash
spark-pulse install --role control             # on the control machine
spark-pulse node join-token --name spark-b     # then run the printed command on each node
```

This machine needs no Docker or NVIDIA stack and keeps no image registry: nodes pull from upstream, or one of them [hosts the registry](../reference/configuration.md#image-registry). To keep a GPU machine out of placement without removing its agent, set it not [schedulable](nodes.md#schedulable). A single box can do the same with its own node: turn **Schedulable** off on the control node and runs go to the peers, while it keeps its agent.

Pick it when you have more than two nodes, or want the control plane on a VM or a small server.

## HA: several replicas over PostgreSQL

Several control planes on one PostgreSQL database. One holds the leader lease and runs everything; the others stand by and proxy to it. A load balancer in front gives agents and browsers one address.

```mermaid
flowchart TB
  LB["Load balancer, TLS"]
  subgraph R["Replicas, no local agent"]
    L["Replica 1, leader"]
    S1["Replica 2, standby"]
    S2["Replica 3, standby"]
  end
  DB[("PostgreSQL")]
  B["Browsers and MCP"] --> LB
  N["Node agents"] --> LB
  LB --> L
  LB --> S1
  LB --> S2
  L <--> DB
  S1 -.-> DB
  S2 -.-> DB
```

It needs three things the other topologies do not: PostgreSQL, a [cluster key](ha-runbook.md#the-cluster-key) shared by every replica, and an `https://` address each replica advertises. [The runbook](ha-runbook.md) sets it up and runs it.

Pick it when the control plane being down for the length of a restart is not acceptable. It does not add throughput: every request lands on the leader.

## Choosing

| | Single box | Control plus nodes | HA |
|---|---|---|---|
| Database | SQLite | SQLite or PostgreSQL | PostgreSQL |
| Control machine runs engines | yes | no | no |
| Survives losing the control machine | no | no | yes, while the database lives |
| Survives losing the database | no | no | no |
| Extra to run | nothing | nothing | PostgreSQL, a load balancer, TLS |

Start on a single box. Moving to agent-only nodes means joining them; moving to HA means a PostgreSQL database; `spark-pulse db copy` carries the database across, so the node ledger, the run history and the CA move with it and no node joins again ([how](ha-runbook.md#moving-from-a-single-control-plane)).

## What fails

| Failure | Without HA | With HA |
|---|---|---|
| The control plane process | The UI and API are down. Engines keep serving. Agents redial until it is back. | A standby takes the lease within 15 s. In-flight commands fail definitely. |
| A node | Its runs go to `error` or `unknown`. Nothing else is touched. | Same. |
| The database | Down. | Down. The leader stops acting within 10 s. Engines keep serving. |
| The cluster key | Not applicable. | Replicas refuse to start. See [the runbook](ha-runbook.md#a-lost-cluster-key). |

The database is the one single point of failure in HA. Run it with synchronous replication or as a managed HA service.

For the wire protocol see [How nodes and the control plane talk](../architecture/communication.md). The [full failure matrix](../architecture/control-plane-ha.md#failure-matrix) has the rest.
