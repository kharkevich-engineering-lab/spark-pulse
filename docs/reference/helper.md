---
title: The privileged helper
description: What the root helper on a node does, which actions it offers, how it is installed and updated, and what a node does without it.
---

The node agent runs as the operator and holds no privilege. Some things a node is asked to do need root, and some reads need capabilities: loading eBPF, writing `/proc/sys/vm`, adding the agent user to the `docker` group, giving the engine caches back to the operator. Those live in a second binary, `spark-pulse-helper`, which runs as three socket-activated root services and answers a closed, typed set of requests from the agent and nobody else.

A node runs without it. Everything the helper does has a fallback (a sudoers rule, an SSH repair, a line for a person to run) or is reported as unavailable. Nothing reads as zero for want of it.

## Why a second binary

The agent is a static musl binary, so it runs on any Linux and cannot `dlopen` the driver's glibc `libnvidia-ml.so.1` ([the measured failure](../research/nvml-support-matrix.md#the-glibc-floor-and-the-static-musl-failure)). The helper is a glibc binary for `aarch64-unknown-linux-gnu` and `x86_64-unknown-linux-gnu`, built on `ubuntu:22.04` by `scripts/build-helper.sh`.

**The glibc floor is 2.35.** `scripts/check-helper-binary.sh` fails a build that needs any `GLIBC_` symbol version above 2.35 (Ubuntu 22.04's), or that links `libnvidia-ml` or `libbpf` as a `NEEDED` entry: NVML is `dlopen`ed at run time and eBPF goes through `aya`, which is pure Rust. The NVML dump measured on the GB10 needed only `GLIBC_2.34`; the enforced floor is 2.35, which leaves that margin.

The same binary has four roles:

| Command | Runs as | What it is |
|---|---|---|
| `spark-pulse-helper serve` | root, `spark-pulse-helper.service` | eBPF probes and the read actions |
| `spark-pulse-helper actions` | root, `spark-pulse-actions.service` | repairs and writes |
| `spark-pulse-helper caches` | root, `spark-pulse-caches.service` | the engine-cache ownership repair, alone |
| `spark-pulse-helper gpu-sensor` | the agent's own user, a child of the agent | the NVML sensor ([host telemetry](host-telemetry.md)) |

`gpu-sensor` is not a service and holds no privilege: no NVML call the sensor makes needs root on a GB10. The agent starts it lazily on the first GPU read, from the `spark-pulse-helper` beside its own executable, and talks to it over stdin and stdout with the same length-prefixed framing. A watchdog aborts the sensor when one sample hangs in the driver; the agent sees the pipe close, restarts it, and falls back to `nvidia-smi` meanwhile.

Two more commands are for tests and CI: `list-actions [--json]` prints the catalogue and `dry-run <name>` runs one action's dry run. `--version` prints the spark-pulse version baked in at build time.

## Trust model

- **Only the agent's uid is answered.** `agent_uid` comes from `/etc/spark-pulse/helper.toml`, which (with its directory) must be root's and not a symlink. A connection whose `SO_PEERCRED` uid is anything else is closed with no reply, before a byte is read.
- **The action set is closed.** Every request is one member of `HelperRequest`'s oneof in `spark_pulse/agent/helper.proto`. An unknown field or oneof member is refused as `UNSUPPORTED` with the request's own id (a newer caller than the helper: the caller goes another way), not ignored; bytes that are not a request at all are `INVALID_ARGUMENT`. An action the unit does not host is `UNSUPPORTED`. Each action declares `timeout_seconds` in its option: the helper's own limit, the longest of which the control plane's wait for a relayed request is derived from, and the limit the helper stamps on the action's thread so every `systemctl`, `loginctl` or other child it runs ends before the action's slot is given back.
- **No argv from the caller, and no path but one.** No action takes argv from the caller: an action that runs a program runs a fixed argv under an empty environment. No action takes a path except **`ChownEngineCaches`**, whose `dirs` are `~/`-relative and confined (`repairs::confine`): each must be `~/.cache/<something>` under the agent user's home, with no `..`, `.` or empty component. The hub cache is accepted only when named exactly, and a symlink anywhere on the way refuses the directory. The walk is fd-based (`O_NOFOLLOW`, same device). Other arguments are enums or bounded values, checked by `validate`, and the facts the helper can see for itself (a netdev behind an RDMA device, the agent's own user name) are checked by `validate_host` rather than taken from the caller.
- **Capabilities are declared, not granted wholesale.** A unit's `CapabilityBoundingSet=`/`AmbientCapabilities=` and `ReadWritePaths=` are exactly the union of what its actions declare. The units run `ProtectSystem=strict`.
- **The agent is a dumb relay.** It forwards an encoded request to the socket the control plane names and returns the encoded reply. A new action needs no agent release, and the agent can ask the helper for nothing that is not in the catalogue.
- **A disruptive repair rides the helper only with sign-in on.** `disruptive` means the action interrupts running work or changes network or boot configuration. The doctor sends a disruptive repair through the helper only while `auth_enabled` is on, so with sign-in off an unauthenticated request can never reach root that way. It falls back to SSH with sudo, or a line to run by hand.

## The three units

Each service is socket-activated by its own `.socket` unit and has its own `RuntimeDirectory=`, because systemd removes a unit's runtime directory when it stops. The socket is `SocketMode=0660`, owned by root and the agent user's primary group, so the helper never needs `CAP_CHOWN` to set it up.

| Unit | Socket | Capabilities | Sandbox |
|---|---|---|---|
| `spark-pulse-helper` (`serve`) | `/run/spark-pulse-helper/helper.sock` | `CAP_BPF CAP_PERFMON CAP_DAC_READ_SEARCH` | `ProtectHome=yes`, no write paths |
| `spark-pulse-actions` (`actions`) | `/run/spark-pulse-actions/actions.sock` | `CAP_DAC_READ_SEARCH` | `ProtectHome=yes`, `ReadWritePaths=` the union below |
| `spark-pulse-caches` (`caches`) | `/run/spark-pulse-caches/caches.sock` | `CAP_CHOWN CAP_FOWNER CAP_DAC_READ_SEARCH` | `ProtectHome=tmpfs` with only the agent's `~/.cache` bound in |

`caches` is a unit of its own so the unit that hosts the fabric and the self-update can never chown. It exits after each request once nothing else is in flight, so the next request starts on a fresh view and on the installed binary. A unit at rest still has its socket listening: the agent's `Hello` starts it, and it reads `RUNNING`. `STOPPED` means the socket itself is not up (no socket with the binary installed, or nothing listening on it), which is why the doctor warns on it for every unit.

`render_helper_units` (`spark_pulse/agent/bootstrap.py`) renders all six unit files from the catalogue, and `render_helper_config` writes `helper.toml` from the same uid. Each service carries `ConditionPathExists=` on `helper.toml` and `RestartPreventExitStatus=2`. `tests/test_helper_units.py` holds the unit files, the declarations and the registry to one another.

## Install

The agent's own `install-helper` installs the helper as root. The binary goes to `/usr/local/lib/spark-pulse/spark-pulse-helper-<sha12>` (root:root 0755, in a root-owned directory), and `ExecStart=` names a symlink to it, so a root service never runs a binary the operator's account can replace. `/var/lib/spark-pulse/helper-stage/` is the agent user's, 0700, and is where updates are staged.

The install runs from:

- **The browser's SSH onboarding.** It installs the helper wherever the node allows root. The report's `helper` entry says `installed`, `unchanged`, `skipped` or `failed`, and none of them fails the onboarding.
- **The join command with `--helper`.** It uses `sudo` on the node.
- **The node page's *Install* / *Reinstall* button**, under Helper, on any node, the control node included (`POST /api/nodes/{id}/helper/install`). It is the way back when the helper cannot update itself. One SSH login puts the root services back and touches nothing else: with the control plane's key and a sudo password where the node was onboarded from here, with an SSH user and password anywhere else. The host key is shown first and the install refuses another one. No secret is kept, and no key is left on the node. With the agent not answering, log in as the user it is installed under: any other login is refused, because the helper serves one account. The doctor's *Install the helper* opens the same dialog.
- **A treat that names it** (`apply: ["helper"]`, which is what MCP uses). The generic repair never installs it.
- **`spark-pulse install-helper` on the control node.** It is the way to install it there first, and to take changed unit files. After that the helper follows the package (below). Where sudo asks for a password with no terminal attached, add `--sudo-password-stdin` and pipe the password in.

A downgrade is refused unless forced (`force_helper`, or `install-helper --force`).

## Signed updates, and who holds the keys

The control plane updates a node's helper after its agent: the agent stages the helper, and the helper's own `UpdateHelper` action verifies and installs it. A peer's agent stages the one in its bundle. The control node's agent is never sent a bundle, so it stages the one its package ships when it starts. `UpdateHelper` takes no path. It reads four fixed names from the stage with `O_NOFOLLOW` into memory and installs only those bytes.

The trust chain (`helper/src/trust.rs`, `scripts/helper-trust.py`):

- **The project's maintainer holds two root keys, offline.** They are 1-of-N: either one can sign. There are two for rotation and recovery, not as a two-person rule. Their public halves are compiled into the helper from `helper/trust/roots.pub`.
- **CI holds a release key.** A root signs a short certificate for it (serial, scope `helper-release`, a `min_serial` ratchet), and the release key signs each helper bundle (target, version, protocol, SHA-256). A node keeps the serial floor in `/etc/spark-pulse/helper-min-serial`, so a revoked certificate stays revoked.
- **Every key and signature is a pair.** Ed25519 plus ML-DSA-65 (FIPS 204), and both halves must verify.

**Today, no roots are compiled in.** The key ceremony and CI signing are still open, so `roots.pub` does not exist and updates are unsigned, behind root's switch: `allow_unsigned_updates` in `helper.toml`, which every install writes `true` and a reinstall keeps at an explicit `false`. Each unit reports `update_mode` (`signed`, `unsigned` or `unavailable`). [Releases and provenance](releases.md#updating-the-helper) has the trade-off and how to turn the switch off.

## The protocol

Framing is a 4-byte big-endian length, then one prost message, at most 1 MiB. Each connection carries one request and one reply. The protocol version is 1 (`PROTOCOL_VERSION`). A helper speaking another version reads as `INCOMPATIBLE`.

- `Hello` answers the unit, version, binary digest, protocol, `capabilities` (what this unit offers here) and `unavailable` (what it knows and cannot offer, with the reason: no BTF, a missing tracepoint, no trust roots).
- `Ping`, `Hello`, `PollEvents` and `ReadStallSummaries` never take an action slot.
- A failure is `Failure{kind, detail}`. `REFUSED` and `INVALID_ARGUMENT` are final: the doctor never retries them over SSH. `PARTIAL` (a step ran and a later one did not: the target is half-done) is never retried either, and `tools/helper.is_partial` is the one place that says so (it also reads the `FAILED` with a `partial: ` opening that a helper from before the kind sent). `FAILED`, `UNSUPPORTED` and an unreachable unit fall to the next transport. A reply that never came is *outcome unknown*, never retried, because the action may have run. That includes a unit that closed the connection after the request was written: only a helper that also hangs up on a `Hello` (it serves another user) never read it, and that is `REFUSED`. Of the errors the agent relays, only `HelperNotDelivered` and `HelperUnavailable` mean "not acted on". A restart that follows an update waits for the actions still running in that unit.

The agent's `InvokeHelper{unit, request}` relays one request. `GetHelperStatus` sends a `Hello` per unit and classifies each one. The control plane picks the unit from the request's declaration (`tools/helper.py`, over `spark_pulse/agent/helper_registry.py`). For a request that changes something the agent sends a `Hello` first: a unit that hangs up on it never read anything (`REFUSED`, not acted on), and a hang-up after the request was written is an unknown outcome, because a crashed unit and a connection cap look the same. The wait for a reply is the action's own declared `timeout_seconds` plus a margin. Once a restart onto a new build is scheduled the unit takes no new action (`REFUSED`, "restarting"; ask again) and waits for those in flight.

## What each unit state means

`GetHelperStatus` classifies each unit on its own, so `serve` can run while `actions` does not. The node page's **Helper** section and the doctor's `helper-serve`, `helper-actions` and `helper-caches` findings show the same reading.

| State | What the agent saw | The doctor | What degrades |
|---|---|---|---|
| `RUNNING` | the unit answered `Hello` on our protocol | `ok`, with the version; warns only if out of date | nothing |
| `ABSENT` | no socket, and no installed binary | `ok`: the node goes without, not a fault | see below; the node stays healthy |
| `STOPPED` | the socket is not listening (refused, timed out, or missing with the binary installed) | warns | as `ABSENT`, until its socket unit is started |
| `INCOMPATIBLE` | the unit answered with another protocol or another unit | warns; needs a reinstall | as `ABSENT`; a protocol change is never an in-place update |
| `REFUSED` | `EACCES` on the socket, or the helper hung up (our uid is not its `agent_uid`) | warns | as `ABSENT` |
| `UNKNOWN` | not asked yet, or an agent too old to ask (`command carries no op`) | `unknown` with the reason, never absent or unhealthy | nothing is concluded; callers keep their fallback |

What a node goes without when a unit is not running:

| Unit | Without it |
|---|---|
| `serve` | No eBPF events: OOM kills, reclaim stalls and RDMA registration failures are not recorded. The node page's stall times read *unavailable: the helper's serve unit is …*, not zero. GPU Xid events still come from the sensor. |
| `actions` | Memory compaction falls back to the agent's sudoers rule (`MemoryCompaction.via: sudo`), or nothing (`none`). The fabric apply uses `sudo -n nmcli`, through the agent's pinned nmcli rules (sudo 1.9.10 or later; on an older sudo it has no rule and needs the helper). Doctor repairs go over SSH with sudo, or as a line to run. Helper updates cannot be installed. |
| `caches` | The engine-cache ownership repair goes over SSH (`chown -R`) on a peer, or as a `sudo chown -R` line on the control node. |

The sensor is separate from the units. If `spark-pulse-helper` is not beside the agent, or NVML does not start, GPU stats come from `nvidia-smi` (`gpu_source: nvidia-smi`), and the Events list says GPU errors are not being watched.

## The actions

Generated from `spark_pulse/agent/helper.proto` by `scripts/generate-reference.py`: the same declarations `spark-pulse-helper list-actions --json` prints. *any* means every unit answers it. The time limit is the helper's own: an action that outlives it answers *timed out*, and its outcome is then unknown. [The doctor](../guide/doctor.md#repairs-and-how-one-picks-its-way-in) says which finding each repair answers.

<!-- generated:helper-actions -->
| Request | Capability name | Unit | Platform | Linux capabilities | Writes | Disruptive | Time limit | What it does |
|---|---|---|---|---|---|---|---|---|
| `Hello` | `protocol.hello` | any | both | none | none | no |  | Ask a unit who it is: its version, binary digest, protocol and what it offers here. |
| `Ping` | `protocol.ping` | any | both | none | none | no |  | Check that a unit answers. |
| `PollEvents` | `events.poll` | serve | Linux | `CAP_BPF`, `CAP_PERFMON`, `CAP_DAC_READ_SEARCH` | none | no |  | Pages the helper's own event ring. The agent's ring assigns the one `seq` and `boot_epoch` the control plane sees for every source. |
| `WriteKernelKnobs` | `action.write_kernel_knobs` | actions | Linux | none | `/proc/sys/vm/drop_caches`, `/proc/sys/vm/compact_memory` | no | 30 s | Fold free memory back into large blocks: write `drop_caches` then `compact_memory`. |
| `UpdateHelper` | `action.update_helper` | actions | both | `CAP_DAC_READ_SEARCH` | `/usr/local/lib/spark-pulse`, `/etc/spark-pulse` | yes | 60 s | Install the helper the agent staged in `/var/lib/spark-pulse/helper-stage/`. |
| `ChownEngineCaches` | `action.chown_engine_caches` | caches | Linux | `CAP_CHOWN`, `CAP_FOWNER`, `CAP_DAC_READ_SEARCH` | `~/.cache` | no | 30 s | Hand the engine caches back to the agent's user: what `chown -R` did over SSH with a typed sudo password. |
| `EnableLinger` | `action.enable_linger` | actions | Linux | none | `/var/lib/systemd/linger` | no | 20 s | `loginctl enable-linger` for the agent's own user: a user unit survives the last logout and starts at boot. |
| `AddAgentUserToGroup` | `action.add_agent_user_to_group` | actions | Linux | none | `/etc/group`, `/etc/group-`, `/etc/gshadow`, `/etc/gshadow-`, `/etc/.pwd.lock` | yes | 20 s | Add the agent's user to a group, so the agent may drive that group's socket. |
| `RestartDocker` | `action.restart_docker` | actions | Linux | none | none | yes | 90 s | Restart `docker.service`. Refused (`REFUSED`) while a container the agent manages (`spark-pulse.managed=true`) is running, unless `force`: the helper asks Docker's socket itself, and when it is up and cannot ask it refuses, because unknown is not "none running". |
| `RestartUserManager` | `action.restart_user_manager` | actions | Linux | none | none | yes | 20 s | Restart `user@<agent uid>.service`, so a group the agent was just given is seen. |
| `MoveAsideBuildkitDb` | `action.move_aside_buildkit_db` | actions | Linux | none | `/var/lib/docker` | yes | 90 s | Move Docker's BuildKit database (`/var/lib/docker/buildkit`, a fixed path) aside to `buildkit.bak-<unix time>` beside it, then restart `docker.service` so it opens a fresh one. |
| `SetTuning` | `action.set_tuning` | actions | Linux | none | `/etc/systemd/system`, `/etc/sysctl.d`, `/proc/sys/vm` | no | 90 s | Apply or restore one node tuning from the embedded catalogue (`helper/catalogue/tunings.json`, exported from `node_tuning.py`; the helper holds no second copy of the commands). |
| `SetConsequentialTuning` | `action.set_consequential_tuning` | actions | Linux | none | `/etc/systemd/system`, `/etc/sysctl.d`, `/proc/sys/vm` | yes | 90 s | The same request for the tunings that change what a person at the machine sees or loses: kept a separate message so `disruptive` is exact. |
| `SetGpuPersistence` | `action.set_gpu_persistence` | actions | Linux | none | `/etc/systemd/system` | no | 60 s | Turn GPU persistence mode on. Takes no argument: the helper picks the way. |
| `SetTimeSync` | `action.set_time_sync` | actions | Linux | none | none | no | 70 s | `timedatectl set-ntp true\|false`, then a read of the answer back. |
| `SetKernelCmdlineSnippet` | `action.set_kernel_cmdline_snippet` | actions | Linux | none | `/etc/default/grub.d`, `/boot/grub` | yes | 160 s | Write (`enabled`) or remove one fixed GRUB drop-in under `/etc/default/grub.d`, then run `update-grub` by constant argv. |
| `SetGpuClockLimit` | `action.set_gpu_clock_limit` | actions | Linux | none | `/etc/systemd/system` | no | 60 s | Limit a GB10's graphics clock (`nvidia-smi -lgc 1400,<max_mhz>`), kept across a reboot by one fixed-text oneshot unit this action writes, and take it away again with `max_mhz = 0` (`nvidia-smi -rgc`, unit disabled and removed). |
| `GetGpuClockLimit` | `action.get_gpu_clock_limit` | actions | Linux | none | none | no | 15 s | What this helper holds: the limit its unit applies, from the unit file, and the GPU's maximum. |
| `SetGpuWiredLimit` | `action.set_gpu_wired_limit` | actions | macOS | none | `/etc/spark-pulse` | no | 45 s | How much memory a Mac's GPU may keep resident (`iogpu.wired_limit_mb`). |
| `PurgeCaches` | `action.purge_caches` | actions | macOS | none | none | no | 70 s | `purge`: drop a Mac's file cache. |
| `SetServingPower` | `action.set_serving_power` | actions | macOS | none | none | no | 30 s | Stop a Mac on mains power from sleeping by itself (`pmset -c sleep 0`). macOS keeps it across a reboot. |
| `SamplePowermetrics` | `action.sample_powermetrics` | actions | macOS | none | none | no | 15 s | One 200 ms look at a Mac's GPU with `powermetrics`, which only root may run. |
| `ConfigureFabricPort` | `action.configure_fabric_port` | actions | Linux | none | none | yes | 60 s | Give one ConnectX port its fabric address through NetworkManager: quiet any other profile on the device, add or modify the profile named `spark-pulse-<netdev>`, bring it up. |
| `ReadStallSummaries` | `stalls.read` | serve | Linux | `CAP_BPF`, `CAP_PERFMON`, `CAP_DAC_READ_SEARCH` | none | no |  | Direct-reclaim and compaction stalls, aggregated in the kernel per cgroup and read here: what a launch that "hung for a minute" cost, and in which container. |
<!-- /generated:helper-actions -->

A Mac's helper runs one unit, `actions`, at `/var/run/spark-pulse-actions/actions.sock`. It offers the requests marked macOS and the ones marked both (`Hello`, `Ping`, `UpdateHelper`), and none of the Linux ones. They need no Linux capabilities. `SetGpuWiredLimit` changes `iogpu.wired_limit_mb`, and `SetServingPower` turns sleep off on mains power (`pmset -c sleep 0`). It takes no number of minutes, because a Mac left idle for longer than that sleeps the moment it is set.

`sudo spark-pulse-agent install-helper` installs it there too, as one LaunchDaemon, `/Library/LaunchDaemons/com.sparkpulse.helper.actions.plist`, whose socket only the agent's user can open. The files, checks and rollback are the ones above. A Mac that joins with `--helper` installs it when `sudo` works without a password and the release carries a Mac helper; otherwise it joins without it and says so. The node page's **Install** and **Reinstall** do the same over SSH. It is updated over the stream as on Linux. macOS has no sealed memory file, so the new binary's version check runs from the root-owned install directory instead, and launchd starts the new helper at the next connection.

A probe that could not attach is reported in `Hello.unavailable` as `ebpf.oom`, `ebpf.reclaim` or `ebpf.rdma`, with the kernel's reason. It never stops the unit.

## Adding an action

1. **Declare it.** Add a request and a reply message to `spark_pulse/agent/helper.proto`, put the request in `HelperRequest`'s oneof and the reply in `HelperReply`'s, and give the request its `(sparkpulse.helper.v1.action)` option: capability name, unit, Linux capabilities, write paths, `disruptive`. That option is the only place these are declared. `helper/build.rs` reads it into the Rust registry, `helper_registry.py` reads it into Python, and the unit files are rendered from it.
2. **Implement it.** Write one `impl Action` in the helper with `available`, `validate`, `validate_host` if the helper must check a fact against the host, `run`, `sample` and `dry_run`. Take no argv and no path from the request. A file the action touches is named in a constant.
3. **Register it.** Add one line to `registry!` in `helper/src/catalogue.rs`.
4. **Test `validate`.** Add a unit test of what it refuses. `scripts/test-helper-sandbox.sh` (CI job `helper-sandbox`) runs every registered action's `dry_run` under its unit's rendered systemd properties, so an action whose declaration is too narrow fails there.
5. **Regenerate the stubs.** Run `scripts/generate-proto.sh`. `tests/test_generate_proto.py` fails on a stale one.

Then give simulation a handler with `@simulated_action("Name")` in `spark_pulse/mock/helper_sim.py`, the one simulated helper, and add the row to the table above.

## Simulation

`SPARK_PULSE_SIM_PROFILE` picks what every simulated node is:

- `spark-with-helper`: all three units `RUNNING`, every eBPF probe attached, one canned event of each kind and stall summaries.
- `spark-without-helper`: all three units `ABSENT`.
- The default `spark`, and `workstation`: no helper facts, so every unit reads `UNKNOWN`.

`web/tests/e2e/helper-present.spec.ts` and `helper-absent.spec.ts` run the node page against the first two, on both Playwright projects:

```bash
./scripts/run-e2e-tests.sh --profile spark-with-helper --file tests/e2e/helper-present.spec.ts
./scripts/run-e2e-tests.sh --profile spark-without-helper --file tests/e2e/helper-absent.spec.ts
```

<!-- generated:helper-actions -->
| Request | Capability name | Unit | Platform | Linux capabilities | Writes | Disruptive | Time limit | What it does |
|---|---|---|---|---|---|---|---|---|
| `Hello` | `protocol.hello` | any | both | none | none | no |  | Ask a unit who it is: its version, binary digest, protocol and what it offers here. |
| `Ping` | `protocol.ping` | any | both | none | none | no |  | Check that a unit answers. |
| `PollEvents` | `events.poll` | serve | Linux | `CAP_BPF`, `CAP_PERFMON`, `CAP_DAC_READ_SEARCH` | none | no |  | Pages the helper's own event ring. The agent's ring assigns the one `seq` and `boot_epoch` the control plane sees for every source |
| `WriteKernelKnobs` | `action.write_kernel_knobs` | actions | Linux | none | `/proc/sys/vm/drop_caches`, `/proc/sys/vm/compact_memory` | no | 30 s | Fold free memory back into large blocks: write `drop_caches` then `compact_memory` |
| `UpdateHelper` | `action.update_helper` | actions | both | `CAP_DAC_READ_SEARCH` | `/usr/local/lib/spark-pulse`, `/etc/spark-pulse` | yes | 60 s | Install the helper the agent staged in `/var/lib/spark-pulse/helper-stage/` |
| `ChownEngineCaches` | `action.chown_engine_caches` | caches | Linux | `CAP_CHOWN`, `CAP_FOWNER`, `CAP_DAC_READ_SEARCH` | `~/.cache` | no | 30 s | Hand the engine caches back to the agent's user: what `chown -R` did over SSH with a typed sudo password |
| `EnableLinger` | `action.enable_linger` | actions | Linux | none | `/var/lib/systemd/linger` | no | 20 s | `loginctl enable-linger` for the agent's own user: a user unit survives the last logout and starts at boot |
| `AddAgentUserToGroup` | `action.add_agent_user_to_group` | actions | Linux | none | `/etc/group`, `/etc/group-`, `/etc/gshadow`, `/etc/gshadow-`, `/etc/.pwd.lock` | yes | 20 s | Add the agent's user to a group, so the agent may drive that group's socket |
| `RestartDocker` | `action.restart_docker` | actions | Linux | none | none | yes | 90 s | Restart `docker.service`. Refused (`REFUSED`) while a container the agent manages (`spark-pulse.managed=true`) is running, unless `force`: the helper asks Docker's socket itself, and when it is up and cannot ask it refuses, because unknown is not "none running" |
| `RestartUserManager` | `action.restart_user_manager` | actions | Linux | none | none | yes | 20 s | Restart `user@<agent uid>.service`, so a group the agent was just given is seen |
| `MoveAsideBuildkitDb` | `action.move_aside_buildkit_db` | actions | Linux | none | `/var/lib/docker` | yes | 90 s | Move Docker's BuildKit database (`/var/lib/docker/buildkit`, a fixed path) aside to `buildkit.bak-<unix time>` beside it, then restart `docker.service` so it opens a fresh one |
| `SetTuning` | `action.set_tuning` | actions | Linux | none | `/etc/systemd/system`, `/etc/sysctl.d`, `/proc/sys/vm` | no | 90 s | Apply or restore one node tuning from the embedded catalogue (`helper/catalogue/tunings.json`, exported from `node_tuning.py`; the helper holds no second copy of the commands) |
| `SetConsequentialTuning` | `action.set_consequential_tuning` | actions | Linux | none | `/etc/systemd/system`, `/etc/sysctl.d`, `/proc/sys/vm` | yes | 90 s | The same request for the tunings that change what a person at the machine sees or loses: kept a separate message so `disruptive` is exact. |
| `SetGpuPersistence` | `action.set_gpu_persistence` | actions | Linux | none | `/etc/systemd/system` | no | 60 s | Turn GPU persistence mode on. Takes no argument: the helper picks the way |
| `SetTimeSync` | `action.set_time_sync` | actions | Linux | none | none | no | 70 s | `timedatectl set-ntp true\|false`, then a read of the answer back |
| `SetKernelCmdlineSnippet` | `action.set_kernel_cmdline_snippet` | actions | Linux | none | `/etc/default/grub.d`, `/boot/grub` | yes | 160 s | Write (`enabled`) or remove one fixed GRUB drop-in under `/etc/default/grub.d`, then run `update-grub` by constant argv |
| `SetGpuWiredLimit` | `action.set_gpu_wired_limit` | actions | macOS | none | `/etc/spark-pulse` | no | 45 s | How much memory a Mac's GPU may keep resident (`iogpu.wired_limit_mb`) |
| `PurgeCaches` | `action.purge_caches` | actions | macOS | none | none | no | 70 s | `purge`: drop a Mac's file cache. |
| `SetServingPower` | `action.set_serving_power` | actions | macOS | none | none | no | 30 s | Stop a Mac on mains power from sleeping by itself (`pmset -c sleep 0`). macOS keeps it across a reboot |
| `SamplePowermetrics` | `action.sample_powermetrics` | actions | macOS | none | none | no | 15 s | One 200 ms look at a Mac's GPU with `powermetrics`, which only root may run |
| `ConfigureFabricPort` | `action.configure_fabric_port` | actions | Linux | none | none | yes | 60 s | Give one ConnectX port its fabric address through NetworkManager: quiet any other profile on the device, add or modify the profile named `spark-pulse-<netdev>`, bring it up |
| `ReadStallSummaries` | `stalls.read` | serve | Linux | `CAP_BPF`, `CAP_PERFMON`, `CAP_DAC_READ_SEARCH` | none | no |  | Direct-reclaim and compaction stalls, aggregated in the kernel per cgroup and read here: what a launch that "hung for a minute" cost, and in which container |
<!-- /generated:helper-actions -->
