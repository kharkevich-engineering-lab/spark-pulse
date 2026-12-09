# Nodes and the cluster

The **Fleet** page (`/cluster`) is where the machines are. It has two tabs over the same hardware: **Nodes**, everything below, and **Monitoring** (`/monitoring`), what each of them is doing right now.

## The registry

A node is a record: a minted id, a display name, an address, whether it is the control plane, an SSH user for bootstrap, its interfaces, and a state — `healthy`, `unknown` or `dead`.

The id is **minted by the server** and never derived from a hostname or `/etc/machine-id`. DGX Sparks ship duplicate machine-ids; keying identity on one is how two machines become one record, and a rename must not move a node's identity either.

Adding a node takes an address. Discovery *offers* peers it found over mDNS (`_spark-pulse._tcp`, `_ssh._tcp`), and typing an address always works — nothing requires discovery to have seen anything.

For how the machines are arranged, see [Topologies](topologies.md); for what each way in needs, [Joining a node](joining.md).

## Schedulable

A node is **schedulable** unless you say otherwise. Set it off on the node's page (or `PATCH /api/nodes/{id}` with `{"schedulable": false}`) to keep new runs, the planner and recipe fit off it, the way a dedicated control machine is kept clear. A run already there is left alone, and the change is refused (409) if it would leave no schedulable node. A node that is awaiting approval, or not yet enrolled, is never schedulable.

## Bootstrap: SSH once, then never

```mermaid
sequenceDiagram
  participant CP as Control plane
  participant N as New node
  CP->>N: SSH: copy the agent binary, install the unit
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
2. **Host key.** Before anything is sent, the dialog asks the node for its SSH host key and shows the fingerprint, the same `SHA256:…` that `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` prints on the node. The install carries the fingerprint you saw, and refuses if the node offers a different one in between. A successful install then records that key in the control plane's own `known_hosts` (`~/.config/spark-pulse/ssh/known_hosts`), which is what every later `ssh`, `scp` and `rsync` verifies against under strict checking — so a model replication to a node you just onboarded works without `ssh-keyscan`, which would have trusted whatever answered rather than what you confirmed. A fabric apply adds the same key under the node's fabric addresses. A node onboarded before this existed is recorded the next time its agent is *installed* through this dialog — with the control plane's own key, since the node already holds it. The stream update (*Update agent*) does not record it: only the SSH install sees the host key, and the agent does not report one.
3. **Report.** Whether the agent dialled home, which unit scope was chosen and why, every step, every privileged call, and anything the install went ahead without.

The same trip installs the privileged helper's root services where the node allows root (the report's `helper` entry says `installed`, `unchanged`, `skipped` with the reason, or `failed`; none of them fails the onboarding). To reinstall it over a newer one, send `"force_helper": true` in the install request (the `install_node_agent` MCP tool takes it too): no signature or version check of the old helper is made.

None of the secrets is kept. The registry keeps the SSH user; the node keeps the control plane's public key, which is what every later SSH — a model rsync, a reinstall — presents. A key you supplied is unlocked on the control plane and used to log in from there; it is not sent to the node.

The API is the same two calls: `GET /api/nodes/{id}/host-key`, then `POST /api/nodes/{id}/install`.

The node dials the control plane by the control node's registry address (or the `control_host` in the request), and checks that name against the control plane's listener certificate before it trusts anything. That certificate is issued at every start, for every name this machine could be dialled by at that moment: its hostname, bare and `.local`, every interface address, the registry's address for it, and loopback. An address that is not covered — one the machine acquired after startup, say — is refused by the install *before* anything is put on the node, naming the addresses that would work; a restart of the control plane picks the new one up.

### Joining without SSH

A node can also be added by running one command on it, with no SSH login from the control plane. **Join a node** (Nodes, or `spark-pulse node join-token --name <name> [--ttl S] [--preapproved]`) mints a single-use **join token** and prints the command, with the token on its own line beside it:

```sh
sh -c 'case "$(uname -m)" in aarch64|arm64) T=aarch64-unknown-linux-musl H=<sha256>;; … *) echo "no agent is shipped for $(uname -m)" >&2; false;; esac \
  && <work in a fresh mktemp -d that runs files, removed on exit: $TMPDIR, else $XDG_RUNTIME_DIR, else ~/.cache> \
  && curl -fsSL --retry 5 --retry-delay 2 "http://<control>:8100/agent/bin?platform=$T" -o spark-pulse-agent \
  && echo "$H  spark-pulse-agent" | sha256sum -c - && chmod +x spark-pulse-agent \
  && ./spark-pulse-agent install --join http://<control>:8100 --control … --enroll-target … \
       --pin <ca pin> --bundle-sha256 <target>=<sha256>,… --token-stdin'
```

(It is one line, run from a throwaway directory that a `trap` removes; the wrapper is one `sh -c`, so it also pastes into fish or csh.) The agent then asks `Join token:` and reads it from the terminal with no echo; paste the token printed beside the command. Piped, it reads the first line of stdin. Everything that needs `sudo` (the drop-ins, the helper's root-owned copy) is done before the token is spent, and the helper's last steps ask sudo again first; `SPARK_PULSE_JOIN_TOKEN` (checked first) and `--token-file <0600 file>` also work.

Run it as the user the agent should run as. What makes this safe over plain HTTP:

- The agent binary and the agent bundle are public (`GET /agent/bin?platform=<target>`, `GET /agent/bundle?platform=<target>`) and trusted **only** by the SHA-256 the command carries. A tampered binary fails `sha256sum -c` and is never run; a tampered bundle is refused before it is unpacked; a platform the command has no hash for is refused. There is no script: the binary installs itself (`spark-pulse-agent install --dry-run --json` shows every file and command first).
- The **token is never in the printed command or on any command line** (an argument is readable by every user through `ps` and `/proc`, and `--token` is refused by name). It is typed at the prompt (no echo), or comes from the environment or a 0600 file, and is presented only on the enrolment listener, over TLS, after the agent has fetched the CA bundle from that listener (`Enrollment.GetTrustBundle`, which carries no token) and checked it against the pin. The token string itself is `sp-join-v1.<ca pin>.<secret>`, so it cannot be separated from its pin, and there is no flag to skip the check. A wrong pin aborts before the token is sent. The token is never on the web port, in a URL, a header or a body.
- The control plane stores only the token's hash. It is single use, lasts 15 minutes by default (60 seconds to an hour), and is shown once.

Redeeming a token issues the node its identity but does not admit it: it lands **awaiting approval** (`state: awaiting_approval`), with the address its enrolment came from, its short hardware fingerprint and its facts. Its session is refused with that reason (the agent retries on its normal backoff), `Renew` does not extend its certificate, and it is never schedulable or offered a run. **Admit** (`POST /api/nodes/{id}/admit`) lets it connect; **Deny** (`/deny`) marks its identity denied and removes its row. A token minted `--preapproved` skips the wait: the operator who minted it already decided. It is refused unless `auth_enabled` is on: with sign-in off, **anyone who can reach the API counts as the operator** (the browser is the only boundary), so a pre-approved token would let any host on the LAN enrol itself in one step; the dialog disables the option then. With sign-in off, approval is not a security control either: whoever can reach the API can mint a token *and* admit the node. That is the same boundary as everything else with sign-in off: such a caller can already deploy any image onto the nodes you have, which is more power than enrolling one more machine. Turn sign-in on before joining nodes you do not control. The fingerprint rules are unchanged, so a reimaged node is still denied. These routes are not MCP tools: a client must not mint a credential or approve its own join.

The command names the control node's own address, never loopback: with none set, minting is refused (400) and says where to set one. IPv6 addresses are bracketed. The listener the token is spent on is open while a join token is live (also after a control-plane restart, on its fixed port) and closes after it expires. `--helper` also installs the privileged helper (it uses `sudo` on the node), `--sudoers` the doctor's sudo rules; `--sudoers` degrades to a warning where sudo is unusable (`--helper` stops before enrolling); a join also takes over the row of an accepted node whose certificate has expired; running the command again on a node that is already enrolled to the same control plane finishes the install without enrolling twice, and refuses one enrolled to another. The installer asks the control plane whether the identity it finds still stands: one that is accepted or awaiting is kept, one that was denied, removed or expired (its own certificate lapsed) is moved aside (`agent-identity.<time>.bak`) and the new token enrols the node again (deny, then rejoin with a new command), no identity at all (`none`) simply enrols, and a control plane that cannot be reached leaves everything as it was. A node whose old identity was denied (a reimage) joins again with a new command: the join takes over the old row, keeping its settings, and puts it back if the join fails. A node awaiting approval is refused by every other action (install, update, doctor, edit) until it is admitted or denied. In simulation, a token whose name starts with `sim-` makes a simulated node redeem it a moment later, so the dialog and Admit can be tried with nothing installed.

### The hardware fingerprint

Enrolment records a fingerprint of the machine — a board serial where one is readable, otherwise a hash of the physical interface names, CPU count and machine-id — and every later connection is compared against it, so a node rebuilt under an already-accepted identity is *denied and surfaced* rather than trusted. Docker's interfaces (`docker0`, `br-*`, and the `veth*` end of every container) are excluded: they come and go with workloads, and a fingerprint that moved when a container stopped would deny a node for running one.

The memory size is excluded for the same reason. The first fingerprint hashed it, and the kernel reports it net of reservations that differ from boot to boot: a DGX Spark came back from a reboot one 4 KiB page larger and was denied as reimaged. The agent still sends that first print as well, unchanged, because a control plane rolled back to before the change compares nothing else; a current one compares only the new print and records it the first time a node that enrolled earlier sends it.

**The versioned print.** Interface *names* are not hardware: Podman's bridges (`podman0`, `cni-podman*`) and a renamed interface changed the print above, so installing Podman could read as a reimage. The agent therefore also sends `fingerprint_v2`, a hash of the sorted **permanent MAC addresses of the physical NICs**, plus the board serial when one is readable. A NIC is physical when `/sys/class/net/<if>/device` exists (bridges, veths, bonds and VLANs have none, so they are excluded for being virtual, not by a list of names; ConnectX ports are included), and its address is permanent when `addr_assign_type` reads `0`. An address a user set or the kernel invented is skipped, and a bond slave's real address is read from `bonding_slave/perm_hwaddr`. The control plane records `fingerprint_v2` the first time a session that presents the key it issued sends it, even if the older print has since moved, and from then on compares only that one. A node whose agent sends none is still judged on the older print, which the agent keeps sending so a rollback finds it. A mismatch is surfaced for a human exactly as before.

The control node is the one machine that cannot be surfaced to anybody — a denied control node is a control plane that exits at startup — so if its own ledger denies it, it says so in the log and re-enrols under the same identity.

### The container runtime

Each node's card names the container runtime its agent reports — `docker 29.2.1`, or `podman 4.9.3 · rootless` — read from the daemon on the agent's socket: Podman names itself `Podman Engine` in its Docker-compatible `/version`, and a rootless daemon, Docker or Podman, says `name=rootless` in `/info`. The agent also reports every CDI device its node's spec directories (`/etc/cdi`, `/var/run/cdi`) name, such as `nvidia.com/gpu=all`, which is how a GPU reaches a Podman container. An agent too old to report a runtime shows none, which means unknown rather than Docker.

## The doctor

Opening a node's row runs the doctor and shows what it found under that row, beside what the machine's ConnectX ports are doing. A diagnosis changes nothing, so it needs no second button, and it no longer covers the list of machines it is about.

The doctor asks why a node is not working. It reads only — the hub already knows the agent's liveness, version and what its Docker daemon answered, and the host checks (the unit, lingering, the docker socket, disk, clock) are read through the node's own agent, so they need no SSH login and work on the control node too. Only the checks that need a login (identity files, reachability from the node) use the control plane's key over SSH, and the whole set falls back to SSH when the agent is down. Every finding says which of three kinds it is: fixable from here, needs a decision (re-enrolment destroys identity, so a program never does it), or needs someone on that machine (a dead disk, a daemon that will not start, a wrong clock).

**Repair what is fixable** acts only on the first kind and checks again afterward. It is the one button that changes anything, and each repair says what it did — a docker-group add now restarts the user's service manager so the group is in effect, rather than sending you to log in again. The control node is diagnosed the same way over its own agent, but not repaired over SSH: upgrade and restart the control plane instead.

One check is about the upgrade rather than the machine: **engine cache ownership**. Engines ran as root until 1.28.2 and run as the operator now, so a node that deployed before then has root-owned files under `~/.cache/vllm`, `~/.cache/flashinfer`, `~/.triton`, `~/.tilelang` and `~/.cache/huggingface`, and the next deploy fails with `Permission denied` on a temp file inside one of them. The doctor names the directories and the counts, repairs a peer with `chown -R`, and on the control node — which it reads over that node's own agent and never repairs over SSH — hands you the `sudo chown -R $USER …` line to run there.

The doctor also looks at **node clean-up**: the desktop, Bluetooth, printing, snapd, the DGX dashboard, the firmware refresh timer, the kernel's watermark boost and the boot splash (advice only), all memory a model could have. It looks only at the items selected in Settings → Memory, and changes one only when you click Apply on that node's row. [The monitoring guide](monitoring.md#memory-the-operating-system-holds) has each item, what it costs and how to undo it.

The doctor also reports the **privileged helper**, one finding per unit: `serve` (eBPF events and privileged reads) and `actions` (memory compaction and root repairs) are separate services, so one can run while the other does not. A helper that was never installed is information, not a fault: the node keeps working and the finding says what it goes without. A unit that is stopped, speaks another protocol, refuses the agent or is out of date warns. A node whose agent is too old to ask is reported as not read, never as absent. The repair never installs the helper; the dialog has its own **Install the helper** button, which re-runs the install over SSH once for both units and then checks again. It is offered only where it can run: not on the control node (run `spark-pulse install-helper` there), not without an SSH login and a sudo path, not for a root agent, and not over a helper newer than the one shipped (reinstall with `force_helper`). On a node enrolled without SSH, re-run its join command with `--helper`. The node's page shows the same lines under Helper, with the command and a copy button on the control node.

The doctor knows **kernels with a reported regression**. `spark_pulse/agent/known_issues.yaml` is a table of rows (id, kernel regex, optional architecture and driver range, severity, source URL, remedy, an optional fix) that ships with the package and is never fetched; a release can update it without code. Two checks read it from one typed `kernel` reading the agent takes (release, `/proc/version`, `CmaTotal` and `CmaFree`, `/proc/cmdline`, the uptime and the GRUB drop-in): `kernel-known-issues` names every row that matches a kernel (the worst leads, the others are named in it) the table lists, and `cma-signature` names `CmaTotal: 0 kB` beside at least 1 GiB of `CmaFree` on an aarch64 NVIDIA kernel with neither `kho=off` nor `cma=` on its command line. A finding says *known regression* and cites the source URL; it never says what caused it, because the thread it comes from does not. After seven days of uptime it adds that a reboot cleared this before. The fix is a **decision**: `kho=off` needs a reboot, and a person chooses between it and a kernel rollback (the doctor does not roll a kernel back). Naming `kho-off` in a treat's `apply` writes `/etc/default/grub.d/99-zz-kho-off.cfg` and runs `update-grub` (helper `SetKernelCmdlineSnippet`: through the helper only while sign-in is on, then SSH with sudo, then the lines to run by hand: the apply and the removal are separate, every command pastes on its own, and the reboot is a warned step of its own, never chained, which on the control node says it takes the control plane down); naming it in `restore` removes it. **Nothing here reboots the node.** Until someone does, the finding reads *applied, waiting for a reboot* (the file is there and `/proc/cmdline` does not carry the word yet), and it turns ok once the running kernel has it. A `kho=off` on the command line with no drop-in of ours is *set outside Spark Pulse*: ok, with nothing to apply or remove. Over SSH the drop-in's prior state is read first and put back exactly if `update-grub` fails; an undo that cannot run is reported as `partial:`.

The API is `GET /api/nodes/{id}/doctor` (diagnose) and `POST /api/nodes/{id}/doctor` (treat). A treat names the clean-ups to change in `apply` and `restore`; without them it never touches one. `apply` may also name `helper`, which installs the privileged helper and is the only way it is installed.

## Diagnostics

Each finding names a remedy, because every condition here is one the cluster can run with — the cost is confusion, not failure:

| Finding | What it means |
|---|---|
| `duplicate_machine_id` | Two nodes report the same `/etc/machine-id` — a known defect on this hardware. Identity here is unaffected, but DHCP leases and mDNS responders keyed on it will fight. |
| `mdns_hostname_churn` | One address has answered under more than one mDNS hostname. That is what a duplicate machine-id looks like from outside, and why a peer seems to move. |
| `interface_no_link_local` | An interface is up with no IPv6 link-local address, which silently disables every `ff02::1` peer sweep on that link. |
| `mdns_unavailable` | Informational: discovery degraded to an empty list. Manual entry still works. |

## Fabric

Every node's ConnectX-7 ports are read from what its agent reports on each heartbeat — the RoCE devices under `/sys/class/infiniband`, the netdev each drives, whether the port is active, and the address and MTU on it — so the Fleet page's **ConnectX fabric** section and the deploy pre-flight see the same thing without logging in.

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

A Spark arrives with its ConnectX ports under NetworkManager's generic DHCP profiles, so a cabled port sits with no address and the pre-flight refuses a multi-node deploy on it. The card plans every node at once, from `NETWORKING.md`'s own scheme: a static `/24` per cable (`192.168.177.0/24` on the lowercase twin, `178` on its capital-P twin; `187/188` and `197/198` for the mesh's other two cables), hosts `.11`, `.12`, `.13` in registry order, MTU 9000, IPv6 link-local off. Each node's `/etc/netplan/40-cx7.yaml` is shown before anything is written.

A node whose fabric is already valid — an address on the lowercase twin, the twins on different subnets, jumbo frames — is left alone and reported as configured, whatever scheme it follows; **Re-address nodes that are already configured** is the one way to overrule that, for a cluster half on one scheme and half on another.

**Configure fabric** applies the plan through each node's own agent — no SSH, and the control node is reached over its own agent like any peer, so it needs no SSH user. The agent drives `nmcli`, which is how DGX OS manages these ports; a raw `/etc/netplan` file made `netplan generate` parse the node's NetworkManager files and one malformed sibling then blocked the apply. The agent quiets any competing profile on a port, brings the connection up, reads the address and MTU back, and pings every peer the plan put on the same subnet. A cable that does not go where the plan assumed is a ping that fails with the link named.

The agent is rootless, so it is granted exactly one privileged command — `sudo nmcli` — by a sudoers drop-in the installer writes (`/etc/sudoers.d/spark-pulse-agent-nmcli`). That is the OS-level half of a two-layer allowlist; the agent's own code refuses to run anything but `nmcli` that way. A node installed before this grant existed, or the control node (which was never installed over SSH), needs the drop-in written once before its fabric can be configured over the agent.

A deploy pins NCCL from the node's registry record — `ethernet_interface`, `infiniband_interfaces`, `fabric_mode` — which the control node fills for itself at startup and nothing used to fill for a peer. A verified apply writes them now, and a node that was already configured by hand is pinned by the same action without a login. The card says whether each node is pinned.

A verified apply also records the addresses it read back, as `fabric_addresses`. That record is what lets a model replication move its bytes over the fabric instead of the management NIC, and the node's confirmed host key is trusted under each of those addresses at the same time, so the transfer passes strict host-key checking without a second scan of anything. A mesh node keeps all of them: it sits on a different `/24` with each peer, and only one of them faces this machine.

For a scheme the planner does not produce, each node's file is editable in the Configure dialog before it is applied. An edited file is written to the node verbatim; the plan's addresses and peer pings no longer describe it, so verification confirms only that the plan's ports came up with an address. A node the plan left configured becomes a target the moment it has an edited file, without turning override on for the rest.

The API is `GET /api/fabric` (the ports and the plan) and `POST /api/fabric/apply` (with an optional `files` map of node id to netplan text for the expert path).

## The agent's version

Every agent reports its version and the SHA-256 of its own binary on each heartbeat. The node list shows the version beside each peer, and says **update available** when the binary is not one this control plane ships — decided from the digest, not the version string, because a version is baked in at build time and can be stale while the bytes are what they are. An older agent that reports no digest is judged by version.

**Update agent** on a peer's row updates it **over the agent's own stream — no SSH**. The control plane sends the bundle it packages; the agent unpacks it beside the running one, verifies the new binary runs, repoints `current`, replies, and restarts its unit onto it. SSH is only for the first bootstrap; a node that already runs an agent never needs it again to move version. The control node's own agent is the packaged binary, so `pip install --upgrade spark-pulse` and a service restart update it.

**Automatic updates** are on by default (`agent_auto_update`, Settings → Cluster; env `SPARK_PULSE_AGENT_AUTO_UPDATE`). A background sweep pushes the packaged bundle to any connected peer whose running binary — matched by SHA-256, not version string — is not the one this control plane ships, so a fleet does not drift behind after an upgrade. Turn it off to pin versions and update by hand. `POST /api/nodes/{id}/update` is the manual trigger.

Releases build the agent with the version semantic-release is about to publish (`SPARK_PULSE_VERSION` into `scripts/build-agent.sh`); before that, every shipped agent reported the version in the checked-in `pyproject.toml`, whatever the release was.

## What "cluster" means here

There is no separate cluster object. A cluster is a deployment of size N: the machines come from the node registry, and what is running on them comes from the deployments. The orchestrator that once owned a `cluster` concept — with its own labels, health checks and REST surface — was removed, and the pages were rebuilt on the two APIs that survived it.
