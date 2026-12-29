---
title: The ConnectX fabric
description: Cable two to four DGX Sparks, let Spark Pulse plan and apply the addresses, and see what each port carries.
---

A DGX Spark has two QSFP ports on its ConnectX-7 card. Runs that span nodes send their GPU traffic over them. Spark Pulse reads the ports from each node's agent on every heartbeat, so the **ConnectX fabric** section of Nodes, each node's **Fabric ports** (its **Hardware** tab) and the deploy pre-flight all see the same thing, with no login.

## The shapes

The shape follows from the cabling and the number of nodes.

| Ports up per node | Nodes | Shape | NCCL |
|---|---|---|---|
| 2 (one cable, both RoCE twins) | any | `direct`: a pair, or a QSFP switch | both RoCE twins in `NCCL_IB_HCA` |
| 4 (both cables) | 2 | `dual`: both cables between a pair | all four twins, no mesh settings |
| 4 (both cables) | 3 | `mesh`: the switchless ring | all four twins plus `NCCL_NET_PLUGIN=none`, `NCCL_IB_SUBNET_AWARE_ROUTING=1`, `NCCL_IB_MERGE_NICS=0` |
| anything else | | refused, with the count | |

One cable already carries 200G. Each QSFP port is two PCIe x4 links, and NCCL reaches the full rate only when it is told both RoCE twins. RoCE devices are recorded as they appear in `/sys/class/infiniband` (`rocep1s0f1`, not the netdev), and both twins of every cabled port are kept.

The three-node ring is cabled node 1 port 0 to node 2 port 1, node 2 port 0 to node 3 port 1, node 3 port 0 to node 1 port 1, where port 0 is the QSFP port next to the RJ-45. It coordinates over the 10G RJ-45 port (`enP7s7`), and the card flags a ring member whose 10G port has no link.

## Configure it

A Spark arrives with its ConnectX ports under NetworkManager's DHCP profiles, so a cabled port has no address and the pre-flight refuses a multi-node deploy on it.

1. On **Nodes**, open **Configure fabric**. It shows every node's planned address and MTU per port before anything changes.
2. The plan gives each cable its own `/24` (`192.168.177.0/24` on the lowercase twin, `192.168.178.0/24` on its capital-P twin; `187` and `188`, `197` and `198` for the ring's other cables). Hosts are `.11`, `.12`, `.13` in registry order, MTU 9000, IPv6 link-local off.
3. Apply it. Each node's own agent does the work, the control node included, so no SSH login is needed. The agent reads each address and MTU back and pings every peer on the same subnet. A cable that does not go where the plan assumed shows up as a failed ping with the link named.

A node whose fabric is already valid (an address on the lowercase twin, the twins on different subnets, jumbo frames) is left alone and reported as configured, whatever scheme it follows. **Re-address nodes that are already configured** overrules that, for a cluster half on one scheme and half on another.

### What does the root work

Where the node's helper offers it, the `actions` unit configures each port and checks every port before it changes any. The report says `via: helper`. Without a helper, the agent runs `nmcli connection` through five sudoers rules that the agent installer wrote (`/etc/sudoers.d/spark-pulse-agent-nmcli`); the report says `via: sudo`. Each rule allows exactly the command the setup runs, on a profile named `spark-pulse-<interface>`. The rules need sudo 1.9.10 or later (Ubuntu 24.04 and DGX OS 7, Debian 12 and Fedora have it; Ubuntu 22.04, Debian 11 and the sudo-rs of Ubuntu 25.10 and later do not read them). On such a node no rule is written: use the helper, or run the five `nmcli` commands yourself. If an earlier release left the wider nmcli rule there, it stays: it still works, it stays because that sudo cannot read the narrower one, and the helper replaces the need for it. Once the helper runs, remove it with `sudo rm /etc/sudoers.d/spark-pulse-agent-nmcli`. A node with none of these needs one first. [The doctor](doctor.md) says which.

### What a deploy then uses

A verified apply writes `ethernet_interface`, `infiniband_interfaces` and `fabric_mode` on the node's record, and a deploy pins NCCL from them. The card says whether each node is pinned. It also records the addresses it read back as `fabric_addresses`. Model copies between nodes then travel over the fabric, and the node's confirmed SSH host key is trusted under those addresses too.

## API

`GET /api/fabric` returns the ports and the plan. `POST /api/fabric/apply` applies it: `node_ids` narrows the nodes and `override` re-addresses configured ones.
