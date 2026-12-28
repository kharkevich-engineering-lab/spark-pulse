---
title: Joining a node
description: Add a machine to the cluster from the browser over SSH, or with one command run on the machine.
---

There are two ways in. Both end the same way: the node's agent holds an mTLS stream to the control plane, and nothing uses SSH again.

| | From the browser | The join command |
|---|---|---|
| Who acts | The control plane logs in to the node over SSH, once | You run one command on the node |
| You need | An SSH login: a password, a key, or the control plane's own key | A shell on the node, with `curl` and `sha256sum` (or `shasum`, on a Mac) |
| The control plane must reach | The node's SSH port | Nothing on the node |
| The node must reach | The control plane's session port (8110) | Its web port (8100), 8110 and the enrolment port 8111 |
| Admission | Admitted as it installs | Waits for you, unless the token is pre-approved |

Use the browser when you can already SSH to the node. Use the join command when the control plane cannot reach the node (NAT, another network), when somebody else owns the node, on a Mac, or when the control plane is [highly available](ha-runbook.md), where a load balancer answers the node.

A node you add needs a name in the registry and an address the control plane can be reached from. The control plane's own address must be set; a command never names loopback.

## From the browser

1. On **Nodes**, add the node's address.
2. Choose **Install agent** (offered as soon as the node is added, and on any peer's row later).
3. Enter the SSH user and one of three ways in: a **password** (used once to place the control plane's public key on the node), a **private key** pasted or uploaded (with its passphrase if it has one), or the **control plane's own key** if the node's `authorized_keys` already holds it. A sudo password is optional; it is used only if the node needs something elevated.
4. Check the host key. The dialog shows the node's SSH fingerprint (`SHA256:…`). Compare it with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the node. The install refuses if the node offers a different key in between.
5. Read the report: whether the agent connected, which unit scope was chosen, every step, every privileged call.

None of the secrets is kept. The node keeps the control plane's public key, which later SSH (a model copy, a reinstall) presents. The control plane keeps the confirmed host key in `~/.config/spark-pulse/ssh/known_hosts`.

The same trip installs the [helper](nodes.md#the-privileged-helper) where the node allows root. Its entry in the report says `installed`, `unchanged`, `skipped` or `failed`, and none of them fails the install. To reinstall over a newer helper, send `"force_helper": true`.

The node dials the control plane at the control node's registry address (or the request's `control_host`) and checks that name against the control plane's certificate. The certificate covers the machine's host name (bare and `.local`), every interface address at start-up, the registry address and loopback. An address the machine acquired later is refused before anything is installed, and the message names the addresses that would work. Restarting the control plane picks the new one up.

The API is `GET /api/nodes/{id}/host-key`, then `POST /api/nodes/{id}/install`.

## With the join command

On the control plane, choose **Join command** on Nodes, or run:

```bash
spark-pulse node join-token --name spark-02
```

Options: `--ttl SECONDS` (60 to 3600, default 900), `--preapproved`, `--sudoers/--no-sudoers`, `--helper`, `--url http://spark-01:8100`.

It prints a command, with the **token on its own line** beside it. Run the command on the node as the user the agent should run as. When the agent asks `Join token:`, paste the token. The token is single use and shown once.

The command is one `sh -c` line, so it pastes into fish or csh too. It downloads the agent from the control plane's web port and runs it only if its SHA-256 matches the one in the command. The token is never in the command, on a command line, or on the web port; it goes over TLS to the enrolment listener only after the agent has checked the control plane's CA against the pin in the command. If a prompt is not possible, the token can come from `SPARK_PULSE_JOIN_TOKEN` or `--token-file <0600 file>`. `--sudo-password-stdin` reads the sudo password from the first line of stdin instead, and cannot be combined with `--token-stdin`.

### Admitting the node

A node that redeems a token lands **awaiting approval**, with the address it came from, a short hardware fingerprint and its facts. It receives no runs and cannot renew its certificate.

- **Admit** (`POST /api/nodes/{id}/admit`) lets it connect.
- **Deny** (`/deny`) refuses its identity and removes its row.

A token made with `--preapproved` skips the wait. It is allowed only when sign-in is on: with sign-in off, anyone who can reach the API counts as the operator, and a pre-approved token would let any host on the network enrol itself. See [Security](security.md). Minting a token and admitting a node are not MCP tools, so a connected client cannot approve its own join.

### Sudo on the node

- `--helper` (**Install the helper**) installs the privileged helper. It needs sudo on the node; the command stops before enrolling if sudo is unusable, except on a Mac, which joins without it and says so.
- `--sudoers` (**Allow node tuning**, on by default) installs the doctor's sudo rules. Where sudo is unusable it warns and skips them; the fabric rule is also skipped where sudo is older than 1.9.10 (see [Fabric](fabric.md)). A Mac has no sudoers rules to install.

Sudo asks for its password on the terminal. Where no terminal is attached, add `--sudo-password-stdin` to the `spark-pulse-agent install` line and pipe the password in. The token then has to come from `--token-file` or `SPARK_PULSE_JOIN_TOKEN`, because stdin carries the password.

On a machine that has the Spark Pulse package, `spark-pulse install --role agent --join http://spark-01:8100 …` does the same install ([CLI](../reference/cli.md#install-roles)).

### Joining again

Running the command again is safe.

- On a node already enrolled to this control plane, it finishes the install without enrolling twice. Enrolled to another control plane, it refuses.
- The installer asks the control plane whether the identity it finds still stands. An identity that is accepted or awaiting is kept. One that was denied, removed or expired is moved aside (`agent-identity.<time>.bak`) and the new token enrols the node again.
- A removed node always has to join again. A node whose identity was denied (for instance after a reimage) joins again with a new command; the join takes over the old row and keeps its settings.
- A node whose certificate expired joins again the same way.

A node that is awaiting approval is refused by every other action (install, update, doctor, edit) until you admit or deny it.

In simulation, a token whose name starts with `sim-` makes a simulated node redeem it a moment later, so you can try the dialog and **Admit** with nothing installed.

## Hardware fingerprint

Enrolment records a fingerprint of the machine, and every later connection is compared with it. A node rebuilt under an accepted identity is denied and surfaced instead of trusted. The print is the permanent MAC addresses of the physical network cards plus the board serial where one can be read. Docker and Podman bridges, virtual interfaces and memory size do not count, so installing a container runtime or rebooting does not change it. A mismatch reads `hardware fingerprint changed; the node may be reimaged`. [Troubleshooting](troubleshooting.md#a-node-was-denied-after-a-hardware-change) says what to do.

## A Mac

An Apple silicon Mac joins either way. Its agent runs as your own launchd job and needs no sudo. For the browser, turn on **Remote Login** in the Mac's Sharing settings first. To have the agent start at boot with nobody logged in, add `--boot` to `spark-pulse node join-token`, so the printed command carries it to the Mac (it needs sudo there). [Macs](macs.md#start-at-boot) covers the rest.

## What the node needs afterwards

A node that joined has no SSH login on record. Its models arrive by the agents' own copy ([replication](models.md#copy-to-other-nodes)), and the doctor repairs it through its helper or hands you the lines to run.
