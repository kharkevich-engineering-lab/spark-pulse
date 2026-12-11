# Cluster agent plan

> **Design record, September 2026.** Shipped as the per-node agent: a Rust binary that dials the control plane over gRPC with mutual TLS, enrolment by token, and one SQL database for state; leader election and the epoch fence came later. The current description is [The node agent](../architecture/agent.md) and [How nodes and the control plane talk](../architecture/communication.md).

Status: proposal, 2026-09-04. Supersedes phase 4 of `native-runtime-plan.md`.

Later decision on leader election and the fence: [Control-plane topologies and HA](../architecture/control-plane-ha.md); how to run each: [Topologies](../guide/topologies.md).

Research basis: four parallel studies of node enrollment, agent transport and
identity, cluster state and failure semantics, and artifact distribution,
against the primary sources of k3s, k0s, Docker Swarm, SwarmKit, Nomad,
Kubernetes, Salt, Tailscale, Talos, Consul, Ray, Slurm, Volcano, Kueue,
JobSet, torchrun, the OCI distribution spec and HuggingFace Hub. Facts here
are cited in those studies. Measurements marked as such were taken this
session, either on the DGX Spark at `spark-a` or against live registries.

## 1. What is being decided

The proposal is to install a per-node agent, enroll it through an interactive
bootstrap that generates or accepts an SSH key, and talk to it over gRPC with
mutual TLS. The control plane keeps the state machine and the credentials.
Artifact distribution becomes a choice between the control node fetching once
and each node downloading directly.

That is the right destination. Three findings should change the order in which
we get there.

## 2. Findings that change the shape

### 2.1 A large part of the motivation is available for two lines of code

Our SSH client passes only `BatchMode=yes`. It sets no `ControlMaster` and no
`ControlPersist`, so every single docker verb pays a fresh TCP and SSH
handshake. Turning on connection multiplexing removes most of the per-operation
latency that motivates the agent, and costs almost nothing.

What multiplexing does **not** give us, and what only an agent can:

- a continuous liveness signal rather than a poll
- a structural distinction between "the node is unreachable" and "the command failed", instead of parsing stderr
- streaming with backpressure and cancellation for logs and pull progress

Those three are real and worth building for. Connection reuse is not one of
them. We should turn multiplexing on first, measure, and let the measurement
tell us how much of the agent's value is liveness rather than speed.

### 2.1a The measurement, taken 2026-09-04

Multiplexing shipped in phase A. These numbers come from
`spark_pulse.tools.ssh.OpenSSHClient` itself with only its `multiplex` flag
changed, against a real GB10 over the LAN, so the comparison is between two
shipping configurations rather than between us and a hand-rolled `ssh`.

| operation | no multiplexing | multiplexed |
|---|---|---|
| round-trip floor (`true`) | 517 ms | 17 ms |
| container list | 527 ms | 36 ms |
| image inspect | 539 ms | 34 ms |
| daemon info | 559 ms | 82 ms |

**Speed is settled, and it is not the agent's case.** The handshake was ~500 ms
of every operation and multiplexing removes it — 12.7x on the sum of medians. A
real peer pre-flight, instrumented, issues 8 SSH commands and now takes 817 ms
end to end where it would have taken about 4.6 seconds; SSH is under one per
cent of a 120-second deploy. Both polling intervals we use — 30 s health checks
and sub-second readiness polls — sit inside the 60 s `ControlPersist` window, so
they keep the master alive rather than paying a fresh handshake, which is what
makes the improvement general rather than confined to bursts.

**The other three did not move, exactly as predicted.**

* *Liveness.* Detecting an unreachable node costs the full 10 s `ConnectTimeout`,
  and multiplexing changes it by 10 ms — it cannot help, because there is no
  master to reuse when the host is gone. It is also poll-only: nothing learns a
  node died until the next command is issued against it.
* *Structural errors.* `_classify_ssh_error` still matches English substrings —
  "no route to host", "connection refused", "permission denied". That is
  precisely the stderr parsing an agent replaces with a typed transport error.
* *Streaming.* Logs and pull progress still have no backpressure or
  cancellation.

**Decision: defer phase D, and do not treat it as blocked on effort.** All three
remaining justifications only bite at more than one node, and that is phase E,
whose *validation* is blocked on a second Spark. Building an agent for failure modes we
cannot exercise would repeat the mistake section 2.2 documents — four things
shipped and broken precisely because multi-node never ran. Two of the three also
have cheaper mitigations worth trying first: a shorter `ConnectTimeout` on
liveness probes specifically, and classifying transport failure by exit status
rather than by message text, which `_raise_if_transport_failure` already does
structurally for exit 255.

Revisit when a second Spark exists and the failure modes can be reproduced.

### 2.2 Four things we already shipped are broken, and multi-node makes them dangerous

None of these have been exercised, because multi-node has never run.

**The deployment state file is not crash-safe.** `_save` writes directly to the
target path with no temp-file-and-rename, and `_load` turns any parse or IO
error into an empty list. A crash or a full disk mid-write truncates the file
permanently, and the control plane then believes there are zero deployments.
Our own secrets code already does atomic replace correctly, though without the
`fsync` that would make it survive power loss.

This is the exact input condition behind Nomad issue 18267, where servers
instructed clients to stop and garbage-collect every allocation they were
running. Today our blast radius is small because reconciliation rebuilds from
container labels. Give an agent a rule that says "absent from the desired set
means stop it" and the same truncation tears down every job on every node.

**Image distribution destroys digest identity.** We stream
`docker save | ssh docker load`. Measured this session on a real image: the
digest changes and `RepoDigests` comes back empty. We deploy by digest-pinned
reference, so a worker seeded this way cannot resolve the image it was handed,
and a later pull re-downloads every layer instead of reusing them. It also puts
2.15 times more bytes on the wire, because the save format stores uncompressed
layers.

**Model distribution verifies nothing.** Our presence check tests that a
snapshot directory exists. HuggingFace's downloader checks file size and never
a hash, and its "already cached" test is a path existence check that follows
symlinks. A truncated transfer reads as success at every layer we have.

**The SSH strict-host-key flag is inverted.** Passing `True` emits
`StrictHostKeyChecking=no`. A test asserts the inverted behaviour, so the bug is
locked in. Two callers pass `True` plainly meaning "be strict".

There is also a fifth, structural one: most cluster operations pass an empty
host, meaning local docker. Ray worker start, every cluster health check, stop,
status and reconciliation all query the control node's own daemon. The health
check that compares NCCL settings across nodes compares the local node with
itself. Today's cluster code cannot drive a second machine at all.

### 2.3 The uplink dominates artifact distribution, not the fast link

For a 400 GB model on a 300 Mb/s uplink:

| Nodes | Each node downloads | Control fetches once, 10 GbE | Control fetches once, ConnectX-7 |
|---|---|---|---|
| 2 | 5h55m | 3h03m | 2h58m |
| 4 | 11h51m | 3h15m | 2h59m |
| 8 | 23h42m | 3h39m | 3h02m |

Fetch-once saves twenty hours at eight nodes. Moving the fan-out from 10 GbE to
the 200 Gb fabric saves thirty-seven minutes of that. Build fetch-once first and
treat the fast link as a bonus. The fabric earns its keep only when the bytes
are already local: a node joining later, a redeploy, a second job on the same
weights, where 400 GB is forty seconds instead of six minutes.

Note also that "200 Gb" is two roughly 95 Gb/s RDMA queue pairs aggregated, per
NVIDIA's own benchmark guide, not a single pipe, and it is an RDMA number rather
than a sockets one. A single SSH stream tops out near 3 Gb/s because OpenSSH's
pipeline is single-threaded, not because the cipher is slow. Measured on ARM
with crypto extensions, AES-128-GCM runs at 82 Gb/s on one core.

## 3. Recommended architecture

### 3.1 Enrollment

Reuse NVIDIA's discovery, but not their key handling. Their `discover-sparks`
browses `_ssh._tcp` over mDNS and then **copies one shared private key to every
node** to make access bidirectional. Compromise of any single Spark then yields
SSH access to all of them. That is the one thing not to carry forward: our
private key never leaves the control plane, and only the public half is pushed.

Discovery itself works. Checked on our Spark this session, which settles an open
question from the research: stock Ubuntu 24.04 ships no avahi service files at
all, so `_ssh._tcp` would find nothing, but **DGX OS does publish
`/etc/avahi/services/ssh.service`**, and `avahi-daemon`, `avahi-browse` and
`ibdev2netdev` are all present. For the switched case NVIDIA ships a netplan
profile using IPv4 link-local, so discovery needs no DHCP and no DNS.

We should still publish our own `_spark-pulse._tcp` record carrying the node id,
port and version, rather than depending on `_ssh._tcp` and then guessing whether
a responder is a Spark or an office printer.

One trap to detect rather than trip over: `spark-vllm-docker`'s networking guide
sets `link-local: []` on the fabric interfaces, which deletes the IPv6
link-local address and silently kills any `ff02::1` sweep on that link. NVIDIA's
own playbook does not set it, so both configurations will be encountered.

**Node identity is a server-minted random UUID.** Not the hostname, and
explicitly not `/etc/machine-id`. DGX Sparks are reported to ship with duplicate
machine-ids, and k0s abandoned machine-id for identity in v1.30 for exactly this
class of reason. Every system surveyed that keys identity on a name has a
documented re-enrollment failure; every system that mints a random id does not.
Keep a machine-id check purely as a diagnostic that warns about duplicates.

The flow, with every secret named and time-boxed:

1. Operator picks discovered nodes or types addresses, and gives a username.
2. Operator supplies an SSH private key, or we generate an ed25519 keypair. Only the public key is ever sent. If a key is supplied, no password is requested.
3. With no key, we ask for the node password once. We show the host key fingerprint and require confirmation before the password is sent. The password is used in-process through asyncssh, never through `sshpass`, is never persisted, and never reaches a log.
4. We add the public key, then verify passwordless SSH works.
5. The control plane mints an enrollment token scoped to that specific node name, valid ten minutes, single use. Nomad scopes tokens to a node name this way; k0sctl uses exactly a ten minute TTL.
6. We install the agent bundle and start it. The installer must detect an existing identity and either converge or refuse loudly. k0s silently ignores the token when a config already exists, which is why re-enrollment there needs a full reset.
7. The agent dials home, presents the token, and receives its certificate. It pins the CA by the SPKI over the whole trust bundle, not one certificate and not the PEM bytes, so that CA renewal does not invalidate every token.
8. The control plane invalidates the token and the installer overwrites the on-host token file.

`sudo` on our Spark requires a password, so the install step probes `sudo -n
true` first and falls back to feeding the password through the SSH channel's
stdin, never through argv or a remote `echo`. We should offer, but never
require, a narrowly scoped sudoers drop-in afterwards covering only
`systemctl start/stop/restart` for our unit.

Two details that will otherwise cost a day each. Ubuntu 24.04 defaults
`PermitRootLogin` to `prohibit-password`, so a password bootstrap as root cannot
work, and our SSH client's `user="root"` default is wrong for this hardware
where onboarding creates a normal sudo user. And certificates must be issued
with `NotBefore` backdated about five minutes, or a node whose clock is behind
rejects the certificate it was just given.

Removal is two distinct actions, never one. **Remove** wipes the node's identity
and requires re-enrollment. **Uninstall, keep identity** allows a reinstall to
rejoin. k3s's uninstall script removes its config but not its node identity,
and that asymmetry is why reinstall works but reimaging fails.

Revocation is a blacklist of node ids with expiry-based sweeping, which is what
Swarm does. It gives real revocation with no CRL and no OCSP, in a few dozen
lines.

### 3.2 Transport and identity

gRPC over `grpcio`'s asyncio API. The agent dials the control plane and holds
one long-lived bidirectional stream, so there is one inbound port on the control
plane rather than one per node, identity is authenticated once per connection,
and heartbeat liveness and command-channel liveness become the same fact.

**Identity is logical, never an address.** Each agent gets a SPIFFE-style URI
subject alternative name, `spiffe://spark-pulse/node/<uuid>`. Nomad deliberately
keeps hostnames and IPs out of agent certificates, because otherwise any service
on a host can impersonate an agent. Put the role in the certificate name and
verify it, because extended key usage will not separate a control plane from a
minion. Identity then survives DHCP, renumbering, and moving a node to the other
link.

Certificates: a ten-year CA whose key never leaves the control node, a one-year
server certificate rotated hot through the dynamic credentials fetcher, and
ninety-day agent certificates renewed at a jittered fifty to eighty percent of
remaining life over the existing authenticated channel. A node switched off past
its expiry must be able to re-obtain a certificate using its node password
rather than a fresh enrollment token, because Swarm has no such fallback and
ships a dedicated error telling you to leave the cluster and rejoin. Ninety days sits deliberately between Consul's 72 hours
and k3s's year: short enough to bound a stolen certificate, long enough that a
node switched off for a fortnight comes back on its own.

Revocation is passive plus a ledger. Most TLS implementations outside browsers
do not check CRL or OCSP at all, so the servicer checks an enrollment ledger on
every connection alongside chain validation. Reimaging is detected by carrying
`boot_id`, machine-id and a hardware fingerprint in the heartbeat: a new key for
an already-accepted uuid, or a fingerprint that no longer matches, is marked
denied and surfaced for a human decision, which is what `salt-key` does.

**Command outcomes travel as payload, never as a gRPC status.** A result that
arrives means the node was reachable and the outcome is definite. No result
means unreachable and the outcome is unknown. This is what makes
unreachable-versus-failed structural instead of a string-matching exercise, and
it sidesteps the trap that a gracefully shutting-down server also returns
`UNAVAILABLE`.

Keepalive needs care in both directions. The server's minimum ping interval must
be below the client's keepalive time, or the connection is killed with
`ENHANCE_YOUR_CALM` and the client silently doubles its interval, so detection
gets slower over hours and nobody knows why. Ten seconds client, twenty server,
five second minimum interval, pings permitted without calls on both sides.

### 3.3 State and failure

**Pull, not push.** Nomad and the kubelet pull and reconcile; Swarm pushes and
had to build sequence numbers, gap detection and a full-versus-delta distinction
to make it safe. For a control plane that restarts, a pull model makes the
restart unobservable to agents.

**SQLite in WAL mode** replaces the JSON file as the source of truth for desired
state, with a single writer thread and all access off the event loop. k3s backs
a Kubernetes API server with SQLite, so it is ample here. An unreadable state
file must refuse to start, not report an empty cluster. Container labels stay,
demoted from source of truth to recovery and adoption index, which is what the
kubelet, Swarm and Compose all do.

**Three states, not two.** Healthy, unknown, dead. Every system surveyed shipped
with two and grew a third afterwards: Nomad's `unknown`, Swarm's `ORPHANED`,
Kubernetes' `Terminating`, Volcano's `Unknown` phase. It is the design decision
most expensive to retrofit.

**Fencing is a cluster uuid plus a controller epoch**, a persisted term raised on every control
plane start and persisted by every agent, which refuses any command carrying a
lower epoch. The same counter doubles as the monotonic desired-state index that
prevents acting on stale state. Leader election is not fencing; the check has to
happen at the resource.

Timings are set by the workload, not by taste. **Corrected 2026-09-04, see
`upstream-cluster-parity.md` §6.3:** the sentence here used to read "torchrun
waits 600 seconds for rendezvous and NCCL waits 600 seconds on a collective".
Neither half is accurate. vLLM's `--nnodes` path is the `mp` executor and
involves no torchrun at all, and NCCL has no collective timeout — 600 seconds
is PyTorch's default `init_process_group` timeout for NCCL (1800 for gloo),
which vLLM leaves alone unless `--distributed-timeout-seconds` is passed, and
vLLM separately waits `VLLM_ENGINE_READY_TIMEOUT_S`, also 600 seconds. The
number the table below is built on is therefore right; the attribution was
not. Anything shorter than it fires while the job is still legitimately
trying.

| Signal | Timing | Action |
|---|---|---|
| Missed heartbeats | 15s | Node suspect. Silent. |
| Still silent | 60s | Node unreachable. No action on the workload. |
| Agent reports a container exit | ~5s | Gang failed. Tear down. |
| Unreachable and rank 0 not serving | 120s | Gang failed. |
| Every rank must reach rendezvous | 120s gate | Fail fast, catching image and config errors in two minutes |
| Rank 0 must be ready | 720s deadline | Gang failed, release GPUs |

The asymmetry is deliberate. Evidence of death acts in seconds. Inference from
silence waits minutes. Never kill a gang because the control plane lost contact
with a node while rank 0 is still serving.

**Teardown is all-or-nothing.** Nobody in the survey restarts a single rank of a
sharded gang. Any rank failing fails the deployment; every rank of a generation
must be confirmed gone before the next generation starts; rank 0 dies first so
the rendezvous collapses cleanly instead of leaving workers in a ten-minute NCCL
timeout; and auto-restart defaults to off, as it does in JobSet and Ray Train.

A rank on an unreachable node cannot be torn down, so its GPU and ports are not
released until an agent confirms the container is gone. Every orphan bug in this
class comes from releasing a resource on inference rather than on evidence, and
with one GPU per node, two gangs sharing a slot is two processes fighting over
the same device.

Idempotency is a deterministic container name carrying deployment, rank and
generation, with Docker's atomic name reservation as the exactly-once primitive.
On a conflict: inspect, adopt if running with matching labels, purge and
recreate if present but stopped, retry with backoff otherwise.

### 3.4 Artifact distribution

**Mode A, control node fetches once, is the default.** A registry on the control
node, either a pull-through cache holding the ghcr credential and serving the
LAN anonymously, or a full local registry seeded with `skopeo copy --all
--preserve-digests`. Both were verified this session to preserve the digest
byte-identically at every hop. Nodes then pull with no credentials at all. Store
the registry base, repository and digest as three fields rather than one opaque
reference, because the host part changes per node while the digest does not.

Weights go by `rsync -a` over the fabric, copying `blobs`, `snapshots`, `refs`
and `trees` together so the relative symlinks survive, then `hf cache verify` on
each node, then an atomic rename into place, then `HF_HUB_OFFLINE=1`. Never let
path existence mean ready.

**Mode B, each node downloads directly**, must be labelled honestly in the UI as
faster to set up and worse for credentials. GitHub supports only classic
personal access tokens for its registry, so there is no way to narrow that
credential per package, and at eight nodes Mode B costs twenty extra hours on a
large model.

Its credential cost can be reduced, though not eliminated. The control node can
mint a bearer scoped to one repository, pull only, from its own token, and hand
that to nodes instead of the broad token. Measured this session: such a token
from ghcr.io was still valid after twenty-four minutes, which comfortably
outlives a 14 GB pull, so the refresh loop can be lazy rather than racing the
transfer. The catch is that GitHub documents no lifetime at all and the
distribution spec permits sixty seconds, so an implementation must re-mint and
retry on a mid-pull 401 rather than trusting the observed window. The
HuggingFace token still has to be present on every node for gated or private
weights, which is why Mode A remains the default.

Do not send model files over gRPC. Serialization dominates and Python cannot
parallelise it. gRPC instructs the agent what to fetch and streams progress; the
agent does the bulk transfer with the right tool.

## 4. Phasing

Each phase carries its own interface work, described in section 8. Shipping the
machinery without the surface is how "unknown" ends up rendered as a spinner.

**Phase A, fix what is broken — shipped (#24).** Atomic writes with fsync for deployment state
and settings, refuse to start on an unreadable state file, the inverted SSH flag
and the test that locks it in, and the empty-host defaults so remote operations
are actually remote. Turn on SSH connection multiplexing and measure. Fill the
end-to-end suite, which currently contains no specs and reports success while
asserting nothing. None of this needs a second machine.

**Phase B, distribution without an agent — shipped (#25).** Local registry or pull-through
cache, digest-preserving image seeding, verified model replication. This
delivers the credential-isolation goal on its own, over SSH, with no agent.
Interface: per-node replication progress, which nodes hold a verified copy, and
the two distribution modes presented by their credential trade-off rather than
by speed.

**Phase C, node registry, pre-flight, and the size-one convergence — shipped (#26, #27, #28).** Persisted
nodes with address, user, key path and interfaces. Non-interactive discovery
reusing mDNS. Pre-flight that checks reachability, docker, GPU, toolkit, image
parity, model presence and free ports, and says exactly what is missing. This is
also where the six-step convergence in section 7 lands, ending with the cluster
orchestrator deleted. Interface: the Cluster page becomes a node registry with
an enrollment wizard, the deploy form gains a node count defaulting to one, and
deployments become rank-aware.

**Phase D, the agent — deferred, see 2.1a.** Enrollment, gRPC transport, mTLS
and the ledger, packaging and upgrade, the state machine above. The gate was the
phase A measurement, and it has been taken: multiplexing removed the latency
(12.7x), and liveness, structural errors and streaming did not move. Those three
are real, but they only bite above one node, which is phase E. Deferred until a
second Spark makes the failure modes reproducible. Interface: three-state node
health, agent version and skew, and the removal actions distinguished.

**Phase E, multi-node bring-up — implemented, unverified.** Everything that can
be built and exercised without a second machine is built and exercised: the
plan resolves each rank's node through the registry and pins that machine's own
interfaces, the start loop runs workers first and rank zero last at two, three
and four nodes, teardown is head-first with an unreachable rank recorded as an
orphan rather than assumed gone, and every size the hardware has no published
topology for is refused at plan time with a reason. All of it is covered in
simulation only. **No part of it has run on two machines**, and the phase is
not done until it has. Interface: multi-node is marked wherever an operator can
reach it — the deploy form's node selector, a multi-node deployment's row and
its expanded view, and the Cluster page — and the banner names the specific
unproven things at the end of section 7 rather than the word "experimental".
The flag flips off, and the badge and banner disappear, when that list is
empty.

## 5. What this costs

Two deployables with a wire contract between them, and every schema change
becomes a two-sided change with a compatibility window. A CA to run, rotate and
back up, where losing the key means re-enrolling every node. An agent to package,
ship and upgrade, with a version skew policy and a rollback path. That is the
recurring cost the SSH approach does not have, and it is why phase D is gated
rather than assumed.

Two specific traps worth budgeting for. Our docker SDK is synchronous, and one
blocking call inside an asyncio handler starves every other RPC in the process,
so a slow pull looks exactly like a dead node. And gRPC does not interrupt a
running handler, so cancellation has to be plumbed explicitly or every closed log
stream leaks a `docker logs -f`.

The agent runs non-root in a dedicated group owning the docker socket. That is
not a security boundary, since docker socket access is root-equivalent, but it
means a path traversal or an unsafe extract cannot become root by accident, only
deliberately through one auditable choke point. Rootless docker does not help
here: its host networking is namespaced rather than real, which multi-node NCCL
over the direct link needs.

## 6. Decisions taken

Every question this plan opened has been settled, most of them by testing on the
Spark rather than by argument.

**python-zeroconf coexists with avahi.** Tested on the Spark with avahi-daemon
running and bound to 5353 on both address families. Our process constructed,
registered a `_spark-pulse._tcp` service, and browsed successfully, finding both
its own record and avahi's `_ssh._tcp` advertisement for the host. Independently,
`avahi-browse` saw the service our process had registered. avahi stayed active
throughout and shutdown was clean. So in-process mDNS is viable and we do not
need to shell out to `avahi-browse`, though keeping it as a cross-check for
clusters configured by NVIDIA's script is still worthwhile.

One caveat the test exposed: browsing with all interfaces announced the service
on the docker bridge and on a veth pair as well as the real network. Restrict
announcements and browsing to the interfaces `ibdev2netdev` reports up plus the
management link, or every container on the host becomes mDNS noise.

**asyncssh is the SSH library.** Spark Pulse is MIT. asyncssh offers EPL-2.0 or
GPL-2.0-or-later, and we take the EPL-2.0 option. EPL-2.0's copyleft is
file-scoped: it reaches modifications of asyncssh's own files, not code that
merely imports it, and it permits commercial use and redistribution. Declaring
it as a dependency in `pyproject.toml`, so that pip fetches it from PyPI, is not
us distributing it at all. The one thing that would change this analysis is
bundling: if we ever ship the control plane as a self-contained archive with its
dependencies inside, asyncssh travels with it and EPL-2.0's source-availability
obligation attaches to that copy. The agent bundle is unaffected, because the
agent speaks gRPC and never needs SSH. This is an engineering reading, not legal
advice; if the project ever ships a bundled commercial distribution, have it
reviewed.

**The web UI accepts an SSH password, in Proxmox's shape.** Proxmox asks for the
peer's password in its cluster-join dialog and gets two structural details right
that we copy. The shareable join blob carries only discovery and trust-pinning
data and never the credential, and the credential field is never pre-filled,
because as their UI says, for security reasons the password has to be entered
manually. Layered on that: the token installer and key paths are offered first,
the password is a disclosed fallback, it is confirmed against the host key
fingerprint before it is sent, it is used once for one node, it is modelled as a
`SecretStr`, it is never persisted or logged, and the endpoint refuses to serve
over plaintext except on loopback.

**A single-node deployment is a cluster of size one.** From now on there is one
code path, and adding a second node is configuration rather than a second
implementation. This is the largest change to the plan above and it reshapes
phase D and E; the architecture for it is being researched separately, with the
explicit goal that onboarding node two introduces no duplicate code.

## 7. Converging on a cluster of size one

Researched 2026-09-04, and **done** — all six steps below are merged, ending
with #28, which flipped the dispatcher and deleted the orchestrator. The
dispatcher no longer refuses a node list, and `runtime: native` became the
default in #30, so the native path is not merely available but the only one.
What follows is the reasoning as it was written; it is kept because the
sequencing argument is the reusable part.

**We are closer than the code suggests.** A size-one cluster already runs end to
end through the native path. `Topology.is_solo` is `size <= 1`, so a one-element
node list is already solo, and planning, starting, listing, stopping and
deleting a deployment with one node in the list all work. The only thing that
refuses it is a single guard in the dispatcher that raises whenever a node list
is present. So the work is not routing solo through the cluster code. It is
growing the working native path from one container to N, and deleting the
cluster code.

**What the survey says about N=1.** Every system looked at treats one node as a
degenerate configuration rather than a special case, and the one that ever had a
distinct single-node path deleted it. Two idioms recur. Never taint, where
colocation is the default and isolation is opt-in, which is k3s, minikube and
Swarm. Or taint then untaint, which is kubeadm and kind. For hardware where the
control plane is also the only GPU, never taint is obviously right.

More useful still, none of them selects a local implementation per call. Swarm's
manager runs its own agent over a unix-socket loopback transport speaking the
identical protocol. k3s aims the ordinary remote join path at localhost. Nomad
seeds the client's server list with the local address so a colocated client goes
over loopback like any other.

**The interface boundary.** A node-bound container service, constructed for one
node, with no host argument on any method. Resolution happens once, in a
registry: the control node gets the local Docker SDK, a peer gets docker over
SSH, simulation gets the mock. The present pattern, where every call site passes
a host that defaults to empty meaning local, is a defect generator rather than a
defect, and it has already fired. Worse, the contract test that exists to catch
this hardcodes a remote address, so the local branch of the remote service has
never been exercised.

**What actually differs at N=1, and it is one thing.** vLLM's rendezvous flags
are stock upstream since 0.11.1 and at one node they are provably never read,
because vLLM derives a file-based store instead of a TCP one below two nodes. So
we can emit them at every size and stop rewriting commands for solo. SGLang
already renders uniformly, and honours its rendezvous address even at one node,
so that address should be loopback rather than the fabric IP.

The single real difference is interface pinning. `NCCL_SOCKET_IFNAME` and
`GLOO_SOCKET_IFNAME` are resolved eagerly, before any rank-count logic, with
find-or-fail semantics. Solo deployments get none of these today because the
topology carries no nodes. The moment a size-one cluster carries a real node,
they would start being emitted on a path that has never had them. That is the
one behavioural regression risk in the whole convergence, and it belongs behind
a node-count gate in one commented place.

**Sequencing.** Branch by abstraction, not strangler fig, and preparatory
refactoring rather than fix-first. Fix-first is impossible here because the
cluster code has no tests and has never run on two machines, so there is no
oracle for what fixed means. Steps one to six need no second Spark.

1. Node registry including the control node itself, populated from the existing discovery code. Nothing consumes it yet.
2. The node-bound service boundary. Make the two implementations signature-identical, bind the node at construction, delete the host argument, and extend the contract test to run every implementation against both a self node and a remote one. The empty-host bug becomes a failing test.
3. Uniform engine rendering at every size, with the interface-pinning gate. Re-verify on the Spark for both engines before going further.
4. Topology becomes total, constraints get enforced at plan time, and the capacity model stops assuming multiple GPUs per node.
5. Start becomes a loop over ranks, workers first and head last, with per-rank container names carrying a generation. At one node every loop has length one and behaviour is unchanged. Re-verify on the Spark.
6. Flip the dispatcher, then delete the cluster orchestrator, its health module, the Ray module and their mocks. This is the first step that removes capability, so it comes last.

**Where this stands, 2026-09-04.** Steps one, two and three are merged. Steps
four and five are written and are waiting on the open pre-flight branch. Step
six is done: the dispatcher no longer refuses a node list, `uses_native` no
longer reads one, and `tools/cluster.py`, `tools/cluster_health.py`,
`tools/ray.py`, `tools/cluster_models.py`, their mocks, their tests and the
whole `/api/cluster/*` router are gone, along with the `/sse/cluster` stream and
the cluster half of the health monitor.

What an operator loses with them, and what replaces it: the cluster list is
`/api/nodes`; cluster status is a deployment and its node count; start and stop
are `POST` and `DELETE /api/deployments`. Two-phase validate-and-rollback of a
cluster launch is gone outright — a native deploy has one phase, and a failed
one is torn down rather than rolled back. Ray is gone outright, and was never
implemented; `native-runtime-plan.md` appendix A keeps its specification. The
lock endpoint is gone because nothing acquires a lock any more: idempotency is
Docker's atomic name reservation, per section 3.3.

Because step six landed before step five, `native_runtime.start` still refuses a
topology larger than one — by name, saying how many ranks were asked for and how
many this build starts. That refusal is the last thing the per-rank loop
deletes.

**A CI finding worth owning.** The end-to-end job has been reporting success
while asserting nothing, because the Playwright suite contains no spec files at
all. I made that worse early in this session by adding a pass-with-no-tests flag
to get the job green. The convergence work should fill that suite, starting with
a size-one deployment through the general path.

**What phase E added on top of the convergence, and what it found.** Growing
the working path from one container to N is done; phase E was the difference
between "N is possible" and "N is complete", and closing it turned up three
things worth recording.

*Interface pinning had no source.* The engines rendered `NCCL_SOCKET_IFNAME`
and friends above one node, and the pre-flight checked the names against the
node — but `plan` built its topology from bare addresses, so the names were
always empty and a multi-node launch would have pinned nothing at all. The
registry record is now what the topology carries. Separately,
`tools/network.py` was a second, unreferenced implementation of the same
mapping, still emitting Ray variables; it and its mock twin and the settings
fields that fed it are deleted, so there is one source of a per-node interface
name and it is the registry.

*Listing filtered on `mode=solo`.* `list_deployments` enumerated managed
containers with a `spark-pulse.mode=solo` filter, which was invisible while
every deployment was solo and wrong the moment one was not: a rank of a
multi-node deployment carries `mode=cluster`, was never enumerated, and the
running deployment was then marked stopped on the absence of a container the
filter had excluded. It filters on the deployment label now.

*The simulation was lying about unreachability.* An unreachable host in the
simulated SSH transport returned a non-zero `SSHResult`, where the real
`OpenSSHClient` raises `SSHError` on ssh's own exit 255. Because
`RemoteNodeService` reads a failed `docker inspect` as "no such container", a
rank on a dead node was **confirmed gone** — released on inference rather than
on evidence, the exact bug 3.3 exists to prevent. The simulated transport now
raises, and the orphan path is exercised because of it.

Refusals added at plan time, each naming what is wrong and what to do: a size
above four, for any engine; three or four nodes on an engine that declares
`mesh: false`; an address not in the node registry; more nodes than the
registry holds; the same machine listed twice; and a parallelism that does not
occupy the topology exactly, in either direction — the old behaviour trimmed
spare peers silently, and a rank with no shard to hold hangs at the rendezvous.

**What stays unproven until a second Spark exists.** *Retired 2026-09-21: two
Sparks ran vLLM tensor-parallel and llama.cpp over RPC across the pair, so the
banner and `web/src/lib/experimental.ts` are gone and §8 of
`upstream-cluster-parity.md` is where what is still unmeasured is tracked. What
follows is the plan as it was written.* This is the list the UI banner renders,
kept in `web/src/lib/experimental.ts`; the two must stay in step, and an item
leaves only when it has been observed on hardware.

Since 2026-09-04 the list is in **two groups**, because "unproven" and
"unknown" are different states and running them together tells an operator
neither. `upstream-cluster-parity.md` carries the evidence for every line.

*Specified and implemented to spec — hardware would confirm, not discover:*

* Whether the rendezvous forms across machines, for either engine.
* Interface pinning against real per-role names. The names now come from each
  node's registry record — read out of `ibdev2netdev`, which is where a
  Spark's RoCE devices actually are — and are checked by the pre-flight
  against `/sys/class/net` and `/sys/class/infiniband`, so a wrong name is
  caught before a launch. But no real fabric name has ever been pinned.
* Whether naming both RoCE twins of a QSFP port reaches full bandwidth.
  NVIDIA's own perftest guide measures 92.57 + 97.28 Gbps across the pair, and
  publishes no `NCCL_IB_HCA` value for Spark at all.
* The switchless ring's two NVIDIA-published NCCL settings behaving as
  documented: `NCCL_IB_SUBNET_AWARE_ROUTING=1` and `NCCL_NET_PLUGIN=none`.
* How an unreachable peer behaves over a real SSH transport. The *bookkeeping*
  is covered: the simulated transport raises the same `SSHError` on an
  unreachable host that `OpenSSHClient` raises on ssh's exit 255, so a gang
  that loses a peer mid-start tears the reachable ranks down and records the
  unreachable one as an outstanding orphan. What is unproven is the transport
  itself — a half-open connection, a stale `ControlMaster`, a node answering
  slowly rather than not at all, and the ten-second `ConnectTimeout` that
  decides how long "unreachable" takes to establish.
* Anything at three or four nodes. Three is NVIDIA's switchless ring; four is
  NVIDIA's maximum and needs a QSFP switch. Neither has been cabled here.

*Documented nowhere — hardware is the only way to find out at all:*

* Whether `NCCL_IB_MERGE_NICS=0` helps or costs on this fabric. Upstream sets
  it for a mesh; NVIDIA sets it nowhere and uses subnet-aware routing, which
  NCCL's source shows solving the same problem without losing aggregation.
* Whether starting workers before rank zero matters, and whether the startup
  gates are set right. Neither engine documents a required order.
* Whether a three-node ring really sustains only half the bandwidth per pair.
* Whether SGLang needs `--enable-dp-attention` across nodes.
* Whether `NCCL_IGNORE_CPU_AFFINITY=1` is the right direction on GB10.

**One hardware fact that changes recipe tuning.** `nvidia-smi` reports no GPU
memory on this hardware, verified: total, used and free all come back as not
available, because the GPU shares the 121 GB unified pool. Our monitoring already
degrades honestly rather than reporting zeros. But it means any capacity check
reading those fields is reading nothing, and a `gpu_memory_utilization` value
copied from an x86 recipe is untrustworthy. NVIDIA's own Spark recipes use 0.4
single-node and 0.8 to 0.9 for two nodes.

## 8. What the operator sees

The plan above is all machinery. This is the surface, and it is where most of
the design's honesty has to live, because an operator cannot read our state
machine.

**Nodes.** The Cluster page becomes a node registry rather than two free-text IP
boxes whose contents vanish on refresh. Each node shows its name, address, the
interfaces we derived rather than guessed, whether it is the control plane, its
agent version once an agent exists, and its state. Adding a node is a wizard:
pick a discovered peer or type an address, choose the installer one-liner or a
key or a password, confirm the host key fingerprint against what the dialog
shows before anything secret is sent, then watch enrollment progress. Removal is
three distinct actions and never one ambiguous button: remove and wipe identity,
uninstall but keep identity so a reinstall rejoins, and forget a node that is
already gone.

**Three states, shown as three states.** Healthy, unknown and dead must be
visually distinct everywhere they appear. Unknown is the one that matters and the
one every surveyed system had to retrofit. A node we cannot reach while its rank
is still serving is amber and says so in words: status unverified, not failed.
Never show a spinner where the honest answer is that we do not know.

**Deployments become rank-aware.** The Jobs page shows one row per deployment
and, expanded, one line per rank with its node, container, state and log tail.
When a gang fails, the failure names the rank and the cause rather than
reporting that the deployment stopped. During startup each rank shows where it
is: pulling, starting, awaiting rendezvous. The two-minute gate exists precisely
so an image that cannot be pulled surfaces in two minutes rather than twelve,
and that is worth nothing if the UI shows a blank spinner throughout.

**The deploy form gains a node count.** Default is one, which is now a cluster of
size one rather than a separate mode. Choosing more nodes picks from the
registry. The preview already shows the rendered command and image; it should
also show the per-rank breakdown and, when the image is absent, say how many
gigabytes will download first.

**Progress that reflects reality.** Image pulls and model replication both report
per-node progress with bytes and a rate, because these are hour-scale operations
on this hardware. The images view already distinguishes not pulled from a newer
digest published; model replication needs the same treatment, including which
nodes hold a verified copy.

**Diagnostics rather than mysteries.** A panel that checks and explains the
things that otherwise cost an afternoon: duplicate machine identifiers across
peers, which is a known defect on this hardware and produces confusing mDNS
symptoms; hostname churn in the mDNS log; interfaces configured without a
link-local address, which silently disables peer sweeps; and whether GPU memory
reporting is available at all, since on this hardware it is not.

**Experimental marking is temporary and flag-driven.** The cluster badge and
banner are backed by `cluster_experimental` rather than hardcoded. When a
two-node bring-up is verified on hardware, the flag flips and both disappear
without a code change. The banner names what is unproven rather than saying
"experimental", and that text shrinks as items are verified.

The marking has to reach every place an operator can *choose* multi-node, not
only the page named after it: the deploy form's node selector carries the badge
before a peer is picked and the full banner once one is, a multi-node
deployment carries the badge in the Inference list and the banner when its row
is expanded, and the Cluster page's own deployment table carries it per row. The
prose lives in one module, `web/src/lib/experimental.ts`, so there is one list
to shorten rather than five to keep in step; the plan itself also carries a
one-line warning saying the same thing, so an operator reading the preview or
the record sees it without the UI.

**Credentials, in the interface.** The two distribution modes are presented with
their real trade-off, not as a speed setting: fetch once keeps every credential
on the control node, direct download is faster to set up and puts a broad
registry token and the model-hub token on every machine. Say that in the UI, not
only in this document.

## 9. The one thing still blocked

A second DGX Spark — and what it blocks is now **validation, not
implementation**. That distinction is the whole of phase E's status and it is
worth stating precisely.

Phases A, B and C are merged and were verified on the one Spark that exists.
Phase D is deferred on the evidence in 2.1a rather than on effort. Phase E is
*written*: the plan resolves every rank against the node registry and pins that
machine's own interfaces, refuses every topology the hardware has no published
configuration for, starts workers before rank zero at two, three and four
nodes, tears down head-first, and books a rank it could not reach as an
outstanding orphan instead of assuming it is gone. There is no missing code
waiting on hardware; there is no design decision waiting on a measurement.

What is waiting is evidence. Everything in phase E is exercised in simulation
and nothing in it has ever run on two machines, so every claim about it is a
claim about what is rendered, ordered, refused and recorded — never about what
serves. A second machine does not unblock building it. It unblocks *believing*
it, one item at a time, against the list at the end of section 7. Until that
list is empty, `cluster_experimental` stays true and the badge and banner stay
up.
