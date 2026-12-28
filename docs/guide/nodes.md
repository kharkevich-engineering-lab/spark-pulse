---
title: Nodes
description: See the machines in a cluster, add and remove them, keep runs off one, and keep their agents current.
---

The **Nodes** page lists every machine. Each row opens a page for that node: what it is doing now, its doctor, its helper and its fabric ports. [Monitoring](monitoring.md) explains the readings.

## What a node is

A node is a record: a name, an address, whether it is the control node, the SSH user used to install it, its interfaces, whether runs may be placed on it, and a state.

| State | Meaning |
|---|---|
| `healthy` | Its agent is connected. |
| `unknown` | The control plane has not heard from it yet, or cannot ask it. The page keeps the last reading and says how old it is. |
| `dead` | It is marked dead. Downloads and health checks skip it. |
| `awaiting_approval` | It joined and no one has admitted it. It gets no runs. See [Joining a node](joining.md). |

The control plane gives every node an id of its own. It does not use a host name or `/etc/machine-id`, because DGX Sparks can ship the same machine id and a rename must not change who a node is.

## What it uses

On a machine that runs models, memory is what you are short of. The agent and the helper are small Rust programs for that reason: no Python and no database on a joined node.

| Running on every node | Memory | Highest seen |
|---|---|---|
| The agent | 6 MB | 13 MB |
| The GPU sensor | 22 MB | 22 MB |
| The helper, its three services together | 42 MB | 47 MB |
| **Together** | **70 MB** | **83 MB** |

That is less than 0.1% of a Spark's 128 GB. Together they used about 0.4% of one CPU core on average. The helper is optional: see [the privileged helper](#the-privileged-helper).

**The control plane is separate.** The web app and API are Python and use about 0.5 GB (0.66 GB at the highest), on the one machine that runs them. To keep a GPU machine free of that, run it elsewhere: see [Topologies](topologies.md).

How it was measured: version 2.16.2 on two DGX Sparks with models loaded, about six hours after the services started. The figures are resident memory (`VmRSS`, and `VmHWM` for the highest) from the node with the higher total; the highest column adds each process's own peak, so it is an upper bound. File cache, which Linux gives back when a model needs it, is not counted. PCs and Macs have not been measured. To check your own node:

```bash
ps -eo rss,args | grep '[s]park-pulse-'
```

## Add a node

[Joining a node](joining.md) has both ways in: from the browser over SSH, or with one command on the node. Typing an address always works. Discovery only suggests peers it saw over mDNS.

For how the machines can be arranged, see [Topologies](topologies.md).

## Schedulable

A node accepts runs unless you turn **Schedulable** off on its page (or `PATCH /api/nodes/{id}` with `{"schedulable": false}`). Then the planner, recipe fit and model downloads leave it alone. The Role column reads `control-only` for the control node and `not schedulable` for a peer.

A run already on the node keeps running. The change is refused (409) if it would leave no schedulable node. A deploy that names no nodes goes where [Automatic placement](deploying.md#where-a-run-goes) finds room among the schedulable ones. This changed: it used to take the control node whenever it was schedulable. A recipe that needs several nodes is not spread for a call that names none.

## Remove a node

**Remove** on the node's page (or `DELETE /api/nodes/{id}`) ends the node's identity. Its certificate no longer opens a session or renews, a live session is closed, and its events, health and doctor history are forgotten.

The agent stays installed on the machine, and the control plane refuses it. To bring the machine back, [join it again](joining.md#joining-again) with a new command. To clear the machine itself, run this on it as the user that installed the agent:

```bash
~/.local/share/spark-pulse/agent/current/bin/spark-pulse-agent uninstall --remove-identity
```

On a Mac the binary is `~/Library/Application Support/spark-pulse/agent/current/bin/spark-pulse-agent`. Without `--remove-identity` the identity is kept, so installing again rejoins as the same node.

Stopping a run and removing it are separate ([Deploying](deploying.md#stopping-and-removing)); removing a node does not stop what is running on it.

## The container runtime

Each node's card names the runtime its agent found, such as `docker 29.2.1` or `podman 4.9.3 · rootless`, and lists the CDI devices (`nvidia.com/gpu=all`) that let a Podman container reach the GPU. A node whose agent is too old to say shows nothing, which means unknown, not Docker. Rootless Podman 6.2.0 cannot start a GPU engine, so the pre-flight refuses it and asks for 6.2.1 or later. [NVIDIA PCs](nvidia-pcs.md) covers Podman.

## The agent's version

Every agent reports its version and the SHA-256 of its binary. The list says **update available** when the binary is not the one this control plane ships. The digest decides, not the version text.

- **Automatic updates** are on by default (**Settings → Nodes → Update agents automatically**, `agent_auto_update`). The control plane pushes its bundle over the agent's own stream to any connected peer that differs. No SSH is involved.
- **Update** on a peer, or `POST /api/nodes/{id}/update`, does it by hand and also updates the helper.
- The control node's agent is the one in the package. `uv tool upgrade spark-pulse` and a service restart move it.

An agent that cannot connect after an update returns to the version it had. The node's agent status (`rolled_back` in `GET /api/nodes`) then reads `needs a look: agent <version> was rolled back on this node`, and the control plane does not push that build again. A different release, or **Update** pressed by hand, tries it again. If an agent is too old to update over its stream, reinstall it from the browser. [Upgrades](upgrades.md) has the order of an upgrade.

## The privileged helper

The agent runs as the operator and holds no root. What needs root goes to `spark-pulse-helper`, run as three small root services (`serve`, `actions`, `caches`). A node without it keeps working and gives up what the doctor names: eBPF events, memory compaction, the fabric setup through the helper, and root repairs. A Mac has one service. [The helper reference](../reference/helper.md) lists what it can do, and [Security](security.md#the-helper) says what it is allowed.

Install it with any of these:

- the browser install, where the node allows root;
- a join command made with `--helper` (**Install the helper** in the dialog);
- on the control node, `spark-pulse install-helper --apply` (add `--sudo-password-stdin` where sudo asks for a password and no terminal is attached);
- **Install** or **Reinstall** in the **Helper** section of the node's **Health** tab. It logs in over SSH once, with the sudo password you type, and keeps neither.

Updates follow the agent's: see [Upgrades](upgrades.md#the-helper).

## Fabric

Each node's ConnectX ports are read from its agent. **Configure fabric** plans and applies addresses for a whole cluster. See [The ConnectX fabric](fabric.md).

## When something is wrong

The doctor, on the **Health** tab of a node's page, asks why it is not working. [The doctor](doctor.md) lists its checks and repairs. [Troubleshooting](troubleshooting.md) is organized by what you see.

The Nodes page also raises a few findings about the cluster itself:

| Finding | What it means |
|---|---|
| `duplicate_machine_id` | Two nodes report the same `/etc/machine-id`. Identity here is unaffected, but DHCP leases and mDNS keyed on it can fight. |
| `mdns_hostname_churn` | One address has answered under more than one mDNS host name. That is what a duplicate machine id looks like from outside. |
| `interface_no_link_local` | An interface is up with no IPv6 link-local address, which silently disables peer sweeps on that link. |
| `mdns_unavailable` | Discovery returned nothing. Typing an address still works. |
