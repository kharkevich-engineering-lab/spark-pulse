# Nodes and the cluster

The **Nodes** page (`/cluster`, and `/monitoring`, which opens it) is where the machines are: one table, and a page per node (`/cluster/:id`) with what it is doing now. [Monitoring](monitoring.md) has what that page reads.

## The registry

A node is a record: a minted id, a display name, an address, whether it is the control plane, an SSH user for bootstrap, its interfaces, whether it is schedulable, and a state: `healthy`, `unknown`, `dead`, or `awaiting_approval` for a node that joined and was not admitted yet.

The id is **minted by the server** and never derived from a hostname or `/etc/machine-id`. DGX Sparks ship duplicate machine-ids; keying identity on one is how two machines become one record, and a rename must not move a node's identity either.

Adding a node takes an address. Discovery *offers* peers it found over mDNS (`_spark-pulse._tcp`, `_ssh._tcp`), and typing an address always works — nothing requires discovery to have seen anything.

For how the machines are arranged, see [Topologies](topologies.md); for what each way in needs, [Joining a node](joining.md).

## Schedulable

A node is **schedulable** unless you say otherwise. Turn **Schedulable** off on the node's page (or `PATCH /api/nodes/{id}` with `{"schedulable": false}`) to keep new runs, the planner, recipe fit and model downloads off it, the way a dedicated control machine is kept clear. The Role column then reads `control-only` for the control node and `not schedulable` for a peer. A run already there is left alone, and the change is refused (409) if it would leave no schedulable node. A node that is awaiting approval, or not yet enrolled, is never schedulable. With the control node switched off, a deploy that names no nodes takes the lowest-id schedulable peers, and the deploy dialog preselects them.

## Bootstrap: SSH once, then never

```mermaid
sequenceDiagram
  participant CP as Control plane
  participant N as New node
  CP->>N: SSH: copy the agent binary, install the unit and the helper
  CP->>N: SSH: hand over a single-use enrolment token
  N->>CP: Enroll(token, CSR, facts)
  CP-->>N: certificate, trust bundle, cluster id, epoch
  N->>CP: Session() — dials out, stays open
  Note over CP,N: every command from here travels this stream
```

SSH carries the agent onto the machine and does nothing else afterwards. The agent then dials the control plane, so the control plane listens on one inbound port for a cluster of any size, identity is authenticated once per connection, and heartbeat liveness and command-channel liveness are the same fact.

The node's private key never leaves the node; the CA key never leaves the control node.

### Installing from the browser

Adding a node registers an address. The install that follows — offered as soon as the node is added, and again from the **Install agent** action on any peer's row — is where the SSH login happens, and it happens once:

1. **Credentials.** The SSH user, and one of three ways in: a **password** (used once to place the control plane's public key on the node, then verified without it), a **private key** pasted or uploaded from the browser, with its passphrase if it has one, or the **control plane's own key** for a node whose `authorized_keys` already holds it. A sudo password is optional and used only if the node needs something elevated — enabling lingering, say, or writing a system unit.
2. **Host key.** Before anything is sent, the dialog asks the node for its SSH host key and shows the fingerprint, the same `SHA256:…` that `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` prints on the node. The install carries the fingerprint you saw, and refuses if the node offers a different one in between. A successful install then records that key in the control plane's own `known_hosts` (`~/.config/spark-pulse/ssh/known_hosts`), which is what every later `ssh`, `scp` and `rsync` verifies against under strict checking — so a model replication to a node you just onboarded works without `ssh-keyscan`, which would have trusted whatever answered rather than what you confirmed. A fabric apply adds the same key under the node's fabric addresses. A node onboarded before this existed is recorded the next time its agent is *installed* through this dialog — with the control plane's own key, since the node already holds it. The stream update (**Update**) does not record it: only the SSH install sees the host key, and the agent does not report one.
3. **Report.** Whether the agent dialled home, which unit scope was chosen and why, every step, every privileged call, and anything the install went ahead without.

The same trip installs the [privileged helper](#the-privileged-helper)'s root services where the node allows root (the report's `helper` entry says `installed`, `unchanged`, `skipped` with the reason, or `failed`; none of them fails the onboarding). To reinstall it over a newer one, send `"force_helper": true` in the install request (the `install_node_agent` MCP tool takes it too): no signature or version check of the old helper is made.

None of the secrets is kept. The registry keeps the SSH user; the node keeps the control plane's public key, which is what every later SSH — a model rsync, a reinstall — presents. A key you supplied is unlocked on the control plane and used to log in from there; it is not sent to the node.

The API is the same two calls: `GET /api/nodes/{id}/host-key`, then `POST /api/nodes/{id}/install`.

The node dials the control plane by the control node's registry address (or the `control_host` in the request), and checks that name against the control plane's listener certificate before it trusts anything. That certificate is issued at every start, for every name this machine could be dialled by at that moment: its hostname, bare and `.local`, every interface address, the registry's address for it, and loopback. An address that is not covered — one the machine acquired after startup, say — is refused by the install *before* anything is put on the node, naming the addresses that would work; a restart of the control plane picks the new one up.

### Joining without SSH

A node can also be added by running one command on it, with no SSH login from the control plane. **Join a node** (Nodes, or `spark-pulse node join-token --name <name> [--ttl S] [--preapproved]`) mints a single-use **join token** and prints the command, with the token on its own line beside it:

```sh
sh -c 'case "$(uname -s)/$(uname -m)" in Linux/aarch64|Linux/arm64) T=aarch64-unknown-linux-musl H=<sha256>;; … *) echo "no agent is shipped for $(uname -s)/$(uname -m)" >&2; false;; esac \
  && <work in a fresh mktemp -d that runs files, removed on exit: $TMPDIR, else $XDG_RUNTIME_DIR, else ~/.cache> \
  && curl -fsSL --retry 5 --retry-delay 2 "http://<control>:8100/agent/bin?platform=$T" -o spark-pulse-agent \
  && <S is sha256sum, or shasum -a 256 where there is none> \
  && echo "$H  spark-pulse-agent" | $S -c - && chmod +x spark-pulse-agent \
  && ./spark-pulse-agent install --join http://<control>:8100 --control … --enroll-target … \
       --pin <ca pin> --bundle-sha256 <target>=<sha256>,… --token-stdin'
```

(It is one line, run from a throwaway directory that a `trap` removes; the wrapper is one `sh -c`, so it also pastes into fish or csh.) The agent then asks `Join token:` and reads it from the terminal with no echo; paste the token printed beside the command. Piped, it reads the first line of stdin. Everything that needs `sudo` (the drop-ins, the helper's root-owned copy) is done before the token is spent, and the helper's last steps ask sudo again first. Sudo asks for its password on the terminal; `--sudo-password-stdin` reads it from the first line of stdin instead, and cannot be combined with `--token-stdin`. `SPARK_PULSE_JOIN_TOKEN` (checked first) and `--token-file <0600 file>` also carry the token.

Run it as the user the agent should run as. What makes this safe over plain HTTP:

- The agent binary and the agent bundle are public (`GET /agent/bin?platform=<target>`, `GET /agent/bundle?platform=<target>`) and trusted **only** by the SHA-256 the command carries. A tampered binary fails the checksum and is never run; a tampered bundle is refused before it is unpacked; a platform the command has no hash for is refused. There is no script: the binary installs itself (`spark-pulse-agent install --dry-run --json` shows every file and command first).
- The **token is never in the printed command or on any command line** (an argument is readable by every user through `ps` and `/proc`, and `--token` is refused by name). It is typed at the prompt (no echo), or comes from the environment or a 0600 file, and is presented only on the enrolment listener, over TLS, after the agent has fetched the CA bundle from that listener (`Enrollment.GetTrustBundle`, which carries no token) and checked it against the pin. The token string itself is `sp-join-v1.<ca pin>.<secret>`, so it cannot be separated from its pin, and there is no flag to skip the check. A wrong pin aborts before the token is sent. The token is never on the web port, in a URL, a header or a body.
- The control plane stores only the token's hash. It is single use, lasts 15 minutes by default (60 seconds to an hour), and is shown once.

Redeeming a token issues the node its identity but does not admit it: it lands **awaiting approval** (`state: awaiting_approval`), with the address its enrolment came from, its short hardware fingerprint and its facts. Its session is refused with that reason (the agent retries on its normal backoff), `Renew` does not extend its certificate, and it is never schedulable or offered a run. **Admit** (`POST /api/nodes/{id}/admit`) lets it connect; **Deny** (`/deny`) marks its identity denied and removes its row. A token minted `--preapproved` skips the wait: the operator who minted it already decided. It is refused unless `auth_enabled` is on: with sign-in off, **anyone who can reach the API counts as the operator** (the browser is the only boundary), so a pre-approved token would let any host on the LAN enrol itself in one step; the dialog disables the option then. With sign-in off, approval is not a security control either: whoever can reach the API can mint a token *and* admit the node. That is the same boundary as everything else with sign-in off: such a caller can already deploy any image onto the nodes you have, which is more power than enrolling one more machine. Turn sign-in on before joining nodes you do not control. The fingerprint rules are unchanged, so a reimaged node is still denied. These routes are not MCP tools: a client must not mint a credential or approve its own join.

The command names the control node's own address, never loopback: with none set, minting is refused (400) and says where to set one. IPv6 addresses are bracketed. The listener the token is spent on is open while a join token is live (also after a control-plane restart, on its fixed port) and closes after it expires. `--helper` also installs the privileged helper (it uses `sudo` on the node), `--sudoers` the doctor's sudo rules; `--sudoers` degrades to a warning where sudo is unusable (`--helper` stops before enrolling); a join also takes over the row of an accepted node whose certificate has expired; running the command again on a node that is already enrolled to the same control plane finishes the install without enrolling twice, and refuses one enrolled to another. The installer asks the control plane whether the identity it finds still stands: one that is accepted or awaiting is kept, one that was denied, removed or expired (its own certificate lapsed) is moved aside (`agent-identity.<time>.bak`) and the new token enrols the node again (deny, then rejoin with a new command), no identity at all (`none`) simply enrols, and a control plane that cannot be reached leaves everything as it was. A node whose old identity was denied (a reimage) joins again with a new command: the join takes over the old row, keeping its settings, and puts it back if the join fails. A node awaiting approval is refused by every other action (install, update, doctor, edit) until it is admitted or denied. In simulation, a token whose name starts with `sim-` makes a simulated node redeem it a moment later, so the dialog and Admit can be tried with nothing installed.

### The hardware fingerprint

Enrolment records a fingerprint of the machine — a board serial where one is readable, otherwise a hash of the physical interface names, CPU count and machine-id — and every later connection is compared against it, so a node rebuilt under an already-accepted identity is *denied and surfaced* rather than trusted. Docker's interfaces (`docker0`, `br-*`, and the `veth*` end of every container) are excluded: they come and go with workloads, and a fingerprint that moved when a container stopped would deny a node for running one.

The memory size is excluded for the same reason. The first fingerprint hashed it, and the kernel reports it net of reservations that differ from boot to boot: a DGX Spark came back from a reboot one 4 KiB page larger and was denied as reimaged. The agent still sends that first print as well, unchanged, because a control plane rolled back to before the change compares nothing else; a current one compares only the new print and records it the first time a node that enrolled earlier sends it.

**The versioned print.** Interface *names* are not hardware: Podman's bridges (`podman0`, `cni-podman*`) and a renamed interface changed the print above, so installing Podman could read as a reimage. The agent therefore also sends `fingerprint_v2`, a hash of the sorted **permanent MAC addresses of the physical NICs**, plus the board serial when one is readable. A NIC is physical when `/sys/class/net/<if>/device` exists (bridges, veths, bonds and VLANs have none, so they are excluded for being virtual, not by a list of names; ConnectX ports are included), and its address is permanent when `addr_assign_type` reads `0`. An address a user set or the kernel invented is skipped, and a bond slave's real address is read from `bonding_slave/perm_hwaddr`. The control plane records `fingerprint_v2` the first time a session that presents the key it issued sends it, even if the older print has since moved, and from then on compares only that one. A node whose agent sends none is still judged on the older print, which the agent keeps sending so a rollback finds it. A mismatch is surfaced for a human exactly as before.

The control node is the one machine that cannot be surfaced to anybody — a denied control node is a control plane that exits at startup — so if its own ledger denies it, it says so in the log and re-enrols under the same identity.

### The privileged helper

The agent runs as the operator and holds no root. What needs root (eBPF events, memory compaction, the fabric, the doctor's repairs) goes to `spark-pulse-helper`, a second binary run as three socket-activated root services: `serve` (reads and events), `actions` (root changes) and `caches` (handing the engine caches back to the agent's user). Each answers only the agent's own uid, and each takes a closed list of actions, none of which accepts a path or a command from the caller. A node without it keeps working, and gives up what the doctor names. The same binary is also the GPU sensor: the agent runs `spark-pulse-helper gpu-sensor` as its own user for NVML readings and Xid events, which needs no root.

It is installed by the browser install where the node allows root, by a join command run with `--helper`, or, on the control node, with `spark-pulse install-helper --apply` (`--sudo-password-stdin` where sudo asks for a password and no terminal is attached). The node page's **Helper** section shows each unit's state and has **Install** (or **Reinstall**), for any node including the control node: it logs in over SSH once, with the sudo password you type, and keeps neither. Use it when a helper is missing, stopped, or failed to update itself. Updates follow the agent's: see [Upgrades](upgrades.md#the-helper).

### The container runtime

Each node's card names the container runtime its agent reports — `docker 29.2.1`, or `podman 4.9.3 · rootless` — read from the daemon on the agent's socket: Podman names itself `Podman Engine` in its Docker-compatible `/version`, and a rootless daemon, Docker or Podman, says `name=rootless` in `/info`. The agent also reports every CDI device its node's spec directories (`/etc/cdi`, `/var/run/cdi`) name, such as `nvidia.com/gpu=all`, which is how a GPU reaches a Podman container. An agent too old to report a runtime shows none, which means unknown rather than Docker.

## The doctor

**Run checks**, in the Doctor section of a node's page, asks why it is not working, and groups what it finds by category with who can fix each. A diagnosis changes nothing; **Repair what is fixable** acts only on what a transport can do here, through the node's helper, over SSH with sudo, or as a line for you to run. [The doctor](doctor.md) lists every check, its privilege and verdicts, how a repair chooses its way in, and the sweep and history behind it. Node clean-ups are in [monitoring](monitoring.md#memory-the-operating-system-holds).

## Diagnostics

Each finding names a remedy, because every condition here is one the cluster can run with — the cost is confusion, not failure:

| Finding | What it means |
|---|---|
| `duplicate_machine_id` | Two nodes report the same `/etc/machine-id` — a known defect on this hardware. Identity here is unaffected, but DHCP leases and mDNS responders keyed on it will fight. |
| `mdns_hostname_churn` | One address has answered under more than one mDNS hostname. That is what a duplicate machine-id looks like from outside, and why a peer seems to move. |
| `interface_no_link_local` | An interface is up with no IPv6 link-local address, which silently disables every `ff02::1` peer sweep on that link. |
| `mdns_unavailable` | Informational: discovery degraded to an empty list. Manual entry still works. |

## Fabric

Every node's ConnectX-7 ports are read from what its agent reports on each heartbeat — the RoCE devices under `/sys/class/infiniband`, the netdev each drives, whether the port is active, and the address and MTU on it — so the Nodes page's **ConnectX fabric** section, each node's **Fabric ports** and the deploy pre-flight see the same thing without logging in.

The shape is worked out from the cabling, with one thing `spark-vllm-docker`'s `autodiscover.sh` cannot know: how many nodes there are.

| Ports up per node | Nodes | Shape | NCCL |
|---|---|---|---|
| 2 (one cable, both twins) | any | `direct` — a pair, or a QSFP switch | both RoCE twins in `NCCL_IB_HCA` |
| 4 (both cables) | 2 | `dual` — both cables between a pair | all four twins, **no** mesh settings |
| 4 (both cables) | 3 | `mesh` — the switchless ring | all four twins plus `NCCL_NET_PLUGIN=none`, `NCCL_IB_SUBNET_AWARE_ROUTING=1`, `NCCL_IB_MERGE_NICS=0` |
| anything else | | refused, by number | |

One cable already carries 200G: each QSFP port is two PCIe x4 links, and NCCL reaches the full rate only when told both RoCE twins. NVIDIA's two-node playbook allows a second cable between two Sparks with all four interfaces addressed; upstream measured no noticeable gain. Both shapes are planned, and the second cable is never given the mesh's settings — `NCCL_IB_MERGE_NICS=0` would throw away exactly the aggregation it is for.

The ring is cabled as NVIDIA's three-Spark playbook draws it: node 1 port 0 to node 2 port 1, node 2 port 0 to node 3 port 1, node 3 port 0 to node 1 port 1, where port 0 is the QSFP port next to the RJ-45. It coordinates over the 10G RJ-45 port (`enP7s7`), so the card flags a ring member whose 10G port has no link. Wi-Fi coordination works with a warning.

RoCE devices are recorded as they appear in `/sys/class/infiniband` — `rocep1s0f1`, not the netdev it drives — and **both** twins of every cabled port are kept: one QSFP port is two RoCE devices sharing a PCIe x4 pair, and naming only one halves the bandwidth silently.

### Configuring it

A Spark arrives with its ConnectX ports under NetworkManager's generic DHCP profiles, so a cabled port sits with no address and the pre-flight refuses a multi-node deploy on it. The card plans every node at once, from `NETWORKING.md`'s own scheme: a static `/24` per cable (`192.168.177.0/24` on the lowercase twin, `178` on its capital-P twin; `187/188` and `197/198` for the mesh's other two cables), hosts `.11`, `.12`, `.13` in registry order, MTU 9000, IPv6 link-local off. The plan is shown before anything is applied.

A node whose fabric is already valid — an address on the lowercase twin, the twins on different subnets, jumbo frames — is left alone and reported as configured, whatever scheme it follows; **Re-address nodes that are already configured** is the one way to overrule that, for a cluster half on one scheme and half on another.

**Configure fabric** applies the plan through each node's own agent — no SSH, and the control node is reached over its own agent like any peer, so it needs no SSH user. The agent drives `nmcli`, which is how DGX OS manages these ports; a raw `/etc/netplan` file made `netplan generate` parse the node's NetworkManager files and one malformed sibling then blocked the apply. The agent quiets any competing profile on a port, brings the connection up, reads the address and MTU back, and pings every peer the plan put on the same subnet. A cable that does not go where the plan assumed is a ping that fails with the link named.

Where the node's helper runs and offers it, the `actions` unit configures each port (`ConfigureFabricPort`), validating every port before it changes any; the report's `via` says `helper`. Otherwise the agent, which is rootless, uses exactly five privileged `nmcli connection` commands (`add`, `modify` for a port and for quieting a competing profile, `up`, `down`), each granted by a sudoers drop-in that pins the verb and the words after each wildcard (a sudoers `*` also matches spaces, so a connection name could carry further `nmcli` properties; sudoers regular expressions would close that but need sudo 1.9.10) the installer writes (`/etc/sudoers.d/spark-pulse-agent-nmcli`); `via` says `sudo`. A node with neither (installed before the grant existed, or the control node with no helper) needs one of them before its fabric can be configured.

A deploy pins NCCL from the node's registry record — `ethernet_interface`, `infiniband_interfaces`, `fabric_mode` — which the control node fills for itself at startup and nothing used to fill for a peer. A verified apply writes them now, and a node that was already configured by hand is pinned by the same action without a login. The card says whether each node is pinned.

A verified apply also records the addresses it read back, as `fabric_addresses`. That record is what lets a model replication move its bytes over the fabric instead of the management NIC, and the node's confirmed host key is trusted under each of those addresses at the same time, so the transfer passes strict host-key checking without a second scan of anything. A mesh node keeps all of them: it sits on a different `/24` with each peer, and only one of them faces this machine.

The Configure dialog shows each node's planned address and MTU per port before anything is applied.

The API is `GET /api/fabric` (the ports and the plan) and `POST /api/fabric/apply` (`node_ids` to narrow it, `override` to re-address configured nodes).

## The agent's version

Every agent reports its version and the SHA-256 of its own binary on each heartbeat. The node list shows the version beside each peer, and says **update available** when the binary is not one this control plane ships — decided from the digest, not the version string, because a version is baked in at build time and can be stale while the bytes are what they are. An older agent that reports no digest is judged by version.

**Update** on a peer (its tooltip reads *Update agent*) updates it **over the agent's own stream — no SSH**. The control plane sends the bundle it packages; the agent unpacks it beside the running one, verifies the new binary runs, repoints `current`, replies, and restarts its unit onto it. SSH is only for the first bootstrap; a node that already runs an agent never needs it again to move version. The control node's own agent is the packaged binary, so `pip install --upgrade spark-pulse` and a service restart update it.

**Automatic updates** are on by default (`agent_auto_update`, Settings → Features → **Automatically update agents**; env `SPARK_PULSE_AGENT_AUTO_UPDATE`). A background sweep pushes the packaged bundle to any connected peer whose running binary — matched by SHA-256, not version string — is not the one this control plane ships, so a fleet does not drift behind after an upgrade. Turn it off to pin versions and update by hand. `POST /api/nodes/{id}/update` is the manual trigger.

Releases build the agent with the version semantic-release is about to publish (`SPARK_PULSE_VERSION` into `scripts/build-agent.sh`); before that, every shipped agent reported the version in the checked-in `pyproject.toml`, whatever the release was.

## What "cluster" means here

There is no separate cluster object. A cluster is a deployment of size N: the machines come from the node registry, and what is running on them comes from the deployments. The orchestrator that once owned a `cluster` concept — with its own labels, health checks and REST surface — was removed, and the pages were rebuilt on the two APIs that survived it.
