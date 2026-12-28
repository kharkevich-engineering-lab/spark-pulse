---
title: Cluster compatibility with spark-vllm-docker
description: Where Spark Pulse follows eugr/spark-vllm-docker for engine, NCCL and fabric behavior, where it differs on purpose, and what has been seen on hardware.
---

## The stance: compatibility, not parity

[`eugr/spark-vllm-docker`](https://github.com/eugr/spark-vllm-docker) is the reference for what an engine, a recipe, a mod and the fabric addressing scheme look like. It is not the reference for how a cluster is run. Recipes, mods, engine images and their flags, the Hugging Face cache layout and the addressing in its `NETWORKING.md` (a `/24` per cable, `.11`, `.12`, `.13`, MTU 9000) stay interchangeable between the two tools. Where a row below is about one of those, matching upstream is the point.

The cluster itself is ours by design: an agent on every node over mTLS, a control plane that coordinates and does not execute, the reconciler, the pre-flight, per-node model presence and the doctor. Upstream's SSH loop over `launch-cluster.sh` is cited here only for engine and NCCL behavior: which flags a rank needs, in what order, with what environment. A **D** row that exists because of this choice says so. It is a decision, not a debt.

Each row names the upstream file and line, what Spark Pulse does and a status. Upstream's `launch-cluster.sh` and `autodiscover.sh` are not read at run time; no checkout of upstream is needed.

## How to read the status

| Status | Meaning |
|---|---|
| **S** specified | A source says what the behavior must be: upstream by file and line, or NVIDIA, NCCL, vLLM or SGLang documentation or source. We implemented what it says. Hardware would confirm that it works, not discover what it should be. |
| **H** observed on hardware | It ran on two DGX Sparks and the row says what was seen. Never inferred from a neighboring row. |
| **U** unspecified | No source answers the question. The row says what was checked. |
| **D** divergence | Upstream has a reason that does not apply to us, two sources disagree and we chose, or the agent architecture makes it another component's job. The row says which. |

### What has been measured

Two DGX Sparks (GB10, aarch64) cabled directly, with the fabric reported as `direct`, ran:

- vLLM tensor parallel across both nodes (`tensor_parallel=2`, NCCL backend).
- llama.cpp across both nodes through its RPC backend, with the worker reached at its fabric address.
- SGLang 1.0 with `--tp 2` on the `sglang/inkling-2-mini` engine variant, with no `--enable-dp-attention`.

Those runs also exercised interface pinning from each node's own record, workers-first start, head-first teardown, the pre-flight across both nodes and the reconciler stopping and deleting across both.

What no run established:

- No NCCL or perftest bandwidth was taken, so whether naming both RoCE twins doubles bandwidth is untested (§5.3).
- Two cables between two nodes get none of the ring settings, so the ring (§2.9) is untested.
- Nothing at three or four nodes has been cabled.
- The generic `sglang` spec (SGLang 0.5.x, which still carries `--enable-dp-attention`) has not crossed a machine.
- An unreachable peer over the real agent channel, such as a half-open connection, has not been exercised.

The NVIDIA, NCCL, vLLM and SGLang sources named below could not be re-read offline. The statements about their source code are as recorded when the rows were written.

---

## 1. Interface discovery

| # | Behavior | Reference | Spark Pulse | Status |
|---|---|---|---|---|
| 1.1 | Read `ibdev2netdev`, keep the ports reported **Up**, in printed order | `autodiscover.sh:72` | `discovery.parse_ibdev2netdev`, `FabricConfig.up_ports`: same order, same filter | **S** |
| 1.2 | Both RoCE twins of a cabled port go into `NCCL_IB_HCA`, comma-joined | `autodiscover.sh:128`; `NETWORKING.md:38` gives `NCCL_IB_HCA=rocep1s0f1,roceP2p1s0f1` | `FabricConfig.ib_hca` is every up RoCE device, and the plan joins them | **H**: both twins were written onto both node records and read back by the deploy |
| 1.3 | Four ports up is a mesh, two is a single cable, anything else is refused by count | `autodiscover.sh:121,160,192` | `build_fabric_config`: same branches and the same refusal. Four ports up on two nodes is `dual` (both cables between a pair) and gets no mesh settings | **D**: upstream reads four ports as a mesh at any size. NVIDIA's two-node playbook allows the second cable, and the mesh's `NCCL_IB_MERGE_NICS=0` would throw away the aggregation that cable is for. This needs the node count, which a per-node script cannot have |
| 1.4 | A mesh names all four RoCE devices | `autodiscover.sh:167` (hardcoded) | Every up device, discovered rather than hardcoded. `NCCL_IB_HCA` is a filter, so order does not select differently | **S** |
| 1.5 | Single cable: the management link is the addressed twin without a capital `P`, else the first addressed one | `autodiscover.sh:132-155`; `NETWORKING.md:37` | `build_fabric_config`, `_has_capital_p` | **H**: `enp1s0f1np1` on both nodes |
| 1.6 | Mesh: the management link is `enP7s7`, else `wlP9s9` with a warning, else refuse | `autodiscover.sh:171-184`; `NETWORKING.md:434`. NVIDIA's ring playbook also exports `NCCL_SOCKET_IFNAME=enP7s7` | `MESH_MANAGEMENT_INTERFACES`: same order, same warning | **S** |
| 1.7 | Every up `enp*` (no capital `P`) must carry an IP, else refuse | `autodiscover.sh:94-101` | `build_fabric_config` error; pre-flight `CHECK_FABRIC` fails | **S** |
| 1.8 | No two CX7 links may share a subnet, else refuse | `autodiscover.sh:103-117`; `NETWORKING.md:133` | `build_fabric_config` error; pre-flight fails | **S** |
| 1.9 | Find peers by SSH-sweeping the subnet for `nvidia-smi` reporting `NVIDIA GB10` | `autodiscover.sh:223-254` | mDNS browse of `_spark-pulse._tcp` and `_ssh._tcp` (`discovery.browse_peers`) plus manual entry. No sweep | **D**, by architecture: a sweep SSHes into every host on the LAN, which is the transport we replaced. [Cluster agent plan](design/cluster-agent-plan.md) §3.1 |
| 1.10 | Interactive per-node confirmation saved to `.env` | `autodiscover.sh:364-442` | Node registry in the database, `POST /api/nodes`, enrolment by join token. Never prompts | **D**, by architecture: a service cannot answer `read -p` |
| 1.11 | Read the head's interfaces and hand the same `ETH_IF` and `IB_IF` to every node | `launch-cluster.sh:957-974` | Each rank is pinned from its own node record | **D**, by architecture: upstream's shape is right only while every Spark is cabled the same. Each node's agent answers for itself |

### Where we ask a node what upstream assumes

Upstream never asks a peer about its own interfaces (1.11). The pre-flight does: each node's agent reports its RoCE links on every heartbeat (`roce_links`) or answers a fabric check, and `discovery.fabric_from_facts` turns that into a `FabricConfig` per node. The checks are in `preflight._check_fabric`, with one rule: **where `autodiscover.sh` returns 1, we fail; where upstream silently does the right thing and we might not have, we warn and name the value to set.**

| Check | Result | Why |
|---|---|---|
| Unaddressed `enp*` twin | Fail | `autodiscover.sh:97` returns 1 |
| Two links on one subnet | Fail | `autodiscover.sh:113` returns 1 |
| Port count neither 2 nor 4 | Fail | `autodiscover.sh:193` returns 1 |
| Mesh with no `enP7s7` or `wlP9s9` | Fail | `autodiscover.sh:181` returns 1 |
| One twin pinned, not both | Warn | Upstream always passes both. Halved bandwidth, not a failure |
| Mesh cabling without the mesh NCCL settings | Warn | Same |
| Wireless coordination | Warn | `autodiscover.sh:179` warns |
| No ConnectX at all | Warn | Upstream refuses because it has nowhere to get `ETH_IF`. We take names from the node record, so the answer is that this runs over sockets and is far slower |

A pinned `NCCL_IB_HCA` is read as the selector grammar NCCL documents, not as a plain list of names (`preflight.selector_names`). A leading `^` makes it an exclusion, so the existence check is skipped. A leading `=` forces exact matching and is not part of a name. An entry may carry `:port[:rail[:plane]]`. Matching is otherwise by prefix, so `mlx5_1` also matches `mlx5_10`.

---

## 2. The NCCL environment

Upstream's per-node flags are `launch-cluster.sh:957-974`. We render the same set per rank from `engines/vllm.py` (`_fabric_env`) and `engines/base.py`.

| # | Variable | Reference | Spark Pulse | Status |
|---|---|---|---|---|
| 2.1 | `VLLM_HOST_IP=<node ip>` | `:960` | Same, per rank | **S** |
| 2.2 | `NCCL_SOCKET_IFNAME`, `GLOO_SOCKET_IFNAME` | `:965,969` | Same, from that node's record | **H**: pinned per rank from each node's own record, and NCCL formed over the fabric |
| 2.3 | `NCCL_IB_HCA` | `:966` | Same, both twins | **H**: both twins named, the rendezvous formed. The bandwidth that naming both is for is unmeasured (§5.3) |
| 2.4 | `NCCL_IB_DISABLE=0` | `:967` | Same. NCCL's default is already 0, so setting it is harmless | **S** |
| 2.5 | `NCCL_IGNORE_CPU_AFFINITY=1` | `:10` | Same, from the `vllm` engine spec's `runtime.env` | **S** for what NCCL does with it; **U** for why GB10 wants it (§5.1) |
| 2.6 | `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` | `:11` | Same, from the `vllm` engine spec | **S** |
| 2.7 | `MN_IF_NAME`, `UCX_NET_DEVICES`, `OMPI_MCA_btl_tcp_if_include`, `TP_SOCKET_IFNAME` | `:963,964,968,970` | Emitted, and inert in our launch. UCX, Open MPI and TensorPipe read them; a `vllm serve` over NCCL and Gloo constructs none of those. Upstream needs them because the same names drive its `mpirun` NCCL tests | **D**: kept for compatibility. It costs nothing and is correct if a `ucc` backend is ever selected |
| 2.8 | Ray variables (`RAY_NODE_IP_ADDRESS`, `RAY_OVERRIDE_NODE_IP_ADDRESS`, `RAY_memory_monitor_refresh_ms`, `RAY_num_prestart_python_workers`, `RAY_object_store_memory`) | `:961,962,971-973` | Not emitted | **D**, by architecture: there is no Ray path. The control plane schedules ranks itself |
| 2.9 | Mesh: `NCCL_NET_PLUGIN=none`, `NCCL_IB_SUBNET_AWARE_ROUTING=1` | `autodiscover.sh:188-189`; `NETWORKING.md:444`. NVIDIA's ring playbook exports the same two | `MESH_NCCL_ENV`, emitted per rank when the node's `fabric_mode` is `mesh` | **S** |
| 2.10 | Mesh: `NCCL_IB_MERGE_NICS=0` | `autodiscover.sh:190`. NVIDIA's playbooks set it nowhere | Emitted in `MESH_NCCL_ENV`. We follow upstream | **D**: two sources disagree, see below |
| 2.11 | `GLOO_SOCKET_IFNAME=lo` at one node | Upstream has no single-node path | Emitted below two nodes | **S**: Gloo otherwise resolves the hostname and falls back to loopback if that fails. `lo` is right only when every rank is on one host, which is the condition |
| 2.12 | SGLang `--dist-init-addr` at one node | Upstream has no SGLang path. `mark-ramsey-ri/sglang-dgx-spark` passes the node's RoCE IP at every size | Loopback below two nodes | **D**: SGLang reads the flag unconditionally, and `127.0.0.1:<port>` is what it derives when the flag is absent. We add `--enable-dp-attention` only above one node, so supplying the flag has no other effect at one node |

### 2.10: `NCCL_IB_MERGE_NICS=0` and subnet-aware routing

Both settings address the same problem, and NCCL's source treats them as alternatives.

- `NCCL_IB_MERGE_NICS` is documented (NCCL 2.20 and later). It defaults to 1 and combines dual-port NICs into one logical device to aggregate bandwidth.
- `NCCL_IB_SUBNET_AWARE_ROUTING` is undocumented (§5.2). Its source (`net_ib/connect.cc`, since v2.30.7-1) shows it is the finer tool: it keeps NIC fusion when every port can reach the peer and un-fuses per peer when one cannot.

So `MERGE_NICS=0` disables fusion globally and costs aggregation wherever both ports reach one peer. NVIDIA's ring playbook sets subnet-aware routing and leaves merging alone. Upstream sets both. We follow upstream and emit all three, because compatibility with it is the goal and in a switchless ring no port reaches every peer, which is where the two settings agree. A two-node or switched cluster that reported mesh cabling would lose bandwidth to `MERGE_NICS=0`, but a mesh at any size other than three is refused at plan time (§4.6).

---

## 3. The container

Upstream assembles `docker run` at `launch-cluster.sh:1075-1108`. The rows below are what each node's agent is asked to create.

| # | Flag | Reference | Spark Pulse | Status |
|---|---|---|---|---|
| 3.1 | `--gpus all -d --network host --name … --entrypoint=` | `:1067,1075` | Same, from the engine spec's `runtime.container` | **S** |
| 3.2 | `--privileged --ipc=host --ulimit nofile=1048576:1048576` | `:1084-1085` | Same (`privileged` defaults to true, `nofile_limit` to 1048576) | **S** |
| 3.3 | Non-privileged profile: `--cap-add=IPC_LOCK --shm-size --device=/dev/infiniband --memory --memory-swap --pids-limit` | `:1081-1082` | Same shape (`shm_size_gb`, `pids_limit`). `/dev/infiniband` is passed only on a node that has it | **S** |
| 3.4 | Cache mounts: Hugging Face home, `~/.cache/vllm`, `~/.cache/flashinfer`, `~/.triton`, `~/.tilelang` | `:12,393-406` | Same, from the `vllm` engine spec's `runtime.cache_mounts`. The planner sets `HF_HOME` | **S** |
| 3.5 | `mkdir -p` every cache directory before `docker run`, locally and on each worker | `:1092-1096`, `:1103-1105` | `ensure_directories` on each rank's node before its container is created | **S** |
| 3.6 | Idle container (`sleep infinity`), then `docker exec` | `:1000,1088` | Same | **S** |
| 3.7 | Serve output redirected to `/proc/1/fd/1`, so `docker logs` carries it | `:1218,1236` | Same, in `backends/docker/lifecycle.py` | **S** |
| 3.8 | Launch script copied to `/workspace/exec-script.sh` and made executable | `:8,939-953` | Same (`state.SCRIPT_PATH`) | **S** |
| 3.9 | Mods: a directory or zip with `run.sh`, extracted to `/workspace/mods/<name>`, run with `WORKSPACE_DIR` set | `:763-825` | Same, `_apply_mods`, with `WORKSPACE_DIR` set to the image's working directory. Runs as root | **S** |
| 3.10 | `--rm` on the container | `:1075` | `auto_remove=False` | **D**: a rank that crashes must stay inspectable. `docker logs` on a removed container returns nothing |
| 3.11 | `-p/--publish` refused in cluster mode | `:574-577` | Ports are published only when the profile is not host-networked, and only on rank 0 | **D**: the same outcome by construction rather than by refusal |
| 3.12 | `earlyoom` as the foreground process | `:996-1002` | Not implemented | **D**: an optional upstream convenience, not a cluster behavior |

---

## 4. Topology, ordering and refusals

| # | Behavior | Reference | Spark Pulse | Status |
|---|---|---|---|---|
| 4.1 | Required nodes = `tp × pp × dp` | `:1259` | `_check_capacity` computes the same product | **S**: vLLM enforces it. Above one node `--nnodes` must divide the world size exactly |
| 4.2 | More nodes than the parallelism needs: trim peers silently | `:1265-1268` | Refuse, naming both numbers | **D**: vLLM raises "must evenly divide the total world size" on every rank, so trimming does not serve on a subset. It fails N containers later than we can say so |
| 4.3 | Fewer nodes than needed: refuse | `:1262-1264` | Same | **S** |
| 4.4 | Rendezvous flags `--nnodes N --node-rank R --master-addr HEAD --master-port 29501`, `--headless` above rank 0 | `:903-904`, `:1214,1231` | Identical, at every size | **H** for vLLM (`world_size=2` over `tcp://…:29501`, NCCL backend) and for SGLang 1.0 on the `sglang/inkling-2-mini` variant (SGLang's own `--dist-init-addr`). **S** for the generic SGLang 0.5.x spec. At `nnodes=1` and `dp=1` the flags are not read by vLLM |
| 4.5 | `--distributed-executor-backend` stripped when not using Ray | `:908,1213,1230` | Always stripped | **S**: with `--nnodes > 1` on CUDA, vLLM resolves the backend to `mp` ahead of any Ray detection and refuses `ray` above one node |
| 4.6 | Mesh is a property of the cabling (four ports up), not of the node count | `autodiscover.sh:121-195` | Same: `fabric_mode` per node, from its own ports. Two refusals upstream has no equivalent for: nodes that disagree about their cabling, and a ring at any size other than three | **S** for the ring size (NVIDIA's `nccl/assets/launch.sh` refuses "ring requires exactly 3 nodes", and its Sync assistant routes four nodes to a switch). **D** for the disagreement refusal, which is ours |
| 4.7 | Engine capability gate: three or more nodes need `capabilities.mesh` | No equivalent | Kept | **D**: stricter than upstream, which gates on nothing. Three nodes behind a switch is legitimate and is refused on an engine with `mesh: false`. Lifting it is an engine-spec edit |
| 4.8 | Ceiling of four nodes | None; `NETWORKING.md:86` points at a switch above two | `MAX_CLUSTER_NODES = 4`, and a switchless ring is refused at any size but three | **S**, see below |
| 4.9 | Create every container first, then launch: all `docker run`s, then all mods, then the serve command | `:1097-1121`, then `:1201-1242` | Same two phases: `_create_rank` for every rank (head first), then `_launch_rank` | **H**: both phases ran across two machines |
| 4.10 | Launch workers first, rank zero last | `:1207-1241` | Same | **H** that it works. **U** for whether the order matters (§5.4) |
| 4.11 | Teardown: head first, then workers | `:640-646` | Same (`DeployPlan.teardown_order`) | **H** for head-first teardown across the pair. The reason is ours: collapse the rendezvous rather than leave workers in a collective timeout |
| 4.12 | Image identity must match across nodes before anything starts | `:1006-1049` | Stronger: every node pulls the digest-pinned reference the plan resolved, and the pre-flight compares each node's digest to the plan's | **S** |
| 4.13 | Refuse to start when passwordless SSH to a worker fails | `:586-598` | Pre-flight `CHECK_REACHABILITY`. A deploy that skips the pre-flight fails at the first operation on that node with `NodeUnreachable` | **D**, by architecture: reachability is the agent channel's to report |
| 4.14 | Already-running container: skip the launch | `:691-713` | Deterministic per-rank names carrying a generation, plus `_reap_earlier_generations`. Docker's atomic name reservation is the idempotency primitive | **D**, by architecture: the reconciler owns convergence ([Cluster agent plan](design/cluster-agent-plan.md) §3.3) |
| 4.15 | Ray head and worker start, `ray status` polling | `:977-994`, `:1166-1186` | None | **D**, by architecture: the agents do what Ray was there for |

### 4.8: the four-node ceiling

NVIDIA documents three arrangements: two nodes on one cable, three nodes in a switchless ring ([NCCL for three Sparks](https://build.nvidia.com/spark/nccl/three-sparks)), and four or more behind a QSFP switch. Its Sync assistant supports two to four devices and routes four to a switch, and its own NCCL launcher aborts with "ring requires exactly 3 nodes". The only four-node switchless setup anyone has published is a community ring that needs a patched NCCL.

So the ceiling stays at four, and a topology whose nodes report `fabric_mode: mesh` at any size other than three is refused at plan time, telling the operator to use three nodes or a switch. Four nodes each reporting one cable plan normally and get no ring settings. A node whose cabling was never recorded is not caught at plan time. The pre-flight catches it, because that node's own `ibdev2netdev` shows four ports up and the mesh-settings check fires.

---

## 5. Unspecified

These are the rows where no consulted source answers the question. None has been measured on hardware, except §5.6 for SGLang 1.0.

### 5.1 Why `NCCL_IGNORE_CPU_AFFINITY=1` on GB10

NCCL documents the variable: by default it uses the intersection of the inherited CPU affinity and the GPU's, and `=1` uses the GPU's alone. What is unspecified is why a DGX Spark wants it. Checked: the NCCL environment guide, the DGX Spark playbooks, and upstream's scripts and README. Upstream sets it at `launch-cluster.sh:10` with no comment. The direction is not obviously safe, since `=1` trusts the GPU-derived mask. We keep it because the reference does.

### 5.2 What `NCCL_IB_SUBNET_AWARE_ROUTING` is

NVIDIA does not document it. It is absent from the NCCL environment guide and its source, and from the release notes index. The source is clear: `NCCL_PARAM(IbSubnetAwareRouting, "IB_SUBNET_AWARE_ROUTING", 0)` in `src/transport/net_ib/connect.cc`, default 0, introduced in v2.30.7-1. It embeds each port's GID in the connection handle and picks a local device that shares a subnet with the peer. The companion `NCCL_IB_SUBNET_PREFIX_LEN` (default 24) is equally undocumented, so a mesh cabled as `/30`s inside one `/24` would not discriminate. NVIDIA's ring playbook and upstream both set the routing flag to 1.

### 5.3 Whether naming both RoCE twins doubles bandwidth

NVIDIA documents that the twins exist (`connect-two-sparks/README.md`) and publishes no `NCCL_IB_HCA` value for DGX Spark. Its own NCCL launcher sets only `NCCL_SOCKET_IFNAME`. It does publish the measurement underneath: two simultaneous `ib_write_bw` runs on the two twins of one port give 92.57 + 97.28 = 189.85 Gbps. Whether NCCL reaches that by being handed both names is unproven, and NCCL's merged-device speed is arithmetic (`mDev->speed += dev->speed`), so it could over-report. Two sources disagree and we follow upstream, since it is the reference for compatibility.

### 5.4 Which process must start first

Neither vLLM nor SGLang documents a start order. vLLM's `parallelism_scaling.md` presents head and worker commands in sequence without sequencing language, and SGLang's SLURM example starts every rank at once. Both converge on a rank-0 store that other ranks retry against until the `init_process_group` timeout, so workers started first block rather than fail. That is a PyTorch property, not an engine guarantee. Upstream starts workers first and so do we. It is our policy, not a documented requirement.

### 5.5 Whether a mesh sustains only 100G per pair

`NETWORKING.md:43` says a three-Spark daisy chain sustains 100G between each pair. NVIDIA publishes no bandwidth figure for the ring, and its playbook says "each CX7 port provides full 200GbE bandwidth". The mechanism fits NVIDIA's perftest data, but the number is a single community claim. A refusal message repeats it and attributes it.

### 5.6 SGLang `--enable-dp-attention` across nodes

The `sglang` engine spec declares `multi_node.extra_args: [--enable-dp-attention]`, sourced from `mark-ramsey-ri/sglang-dgx-spark` as a workaround for FlashInfer's all-reduce fusion failing across nodes. No SGLang issue, PR, doc or source at `v0.5.10.post1` contains that error string, and SGLang's own verified DGX Spark two-node entry ([PR #33131](https://github.com/sgl-project/sglang/pull/33131)) uses neither that flag nor `--disable-cuda-graph`. The generic spec is left as it is: changing an engine default on one community source contradicting another, with no hardware to settle it, is guessing.

SGLang 1.0 removed the flag, and the `sglang/inkling-2-mini` variant ran `--tp 2` across two Sparks without it. For SGLang 0.5.x the question is open.

---

## 6. Corrections to things we used to say

The code and its comments now say the following, and each was once stated with more certainty than the evidence supported.

- **`NCCL_IB_HCA` is not find-or-fail.** `NCCL_SOCKET_IFNAME` is: NCCL's selector comments "find or fail". A `NCCL_IB_HCA` that matches no device leaves NCCL with zero IB devices and falls through to TCP sockets at INFO level (`plugin/net.cc`). The run comes up and serves at a fraction of the fabric's bandwidth with nothing in the log. That is worse than an abort.
- **A trimmed topology does not hang.** vLLM refuses first, at argument validation (4.2).
- **There is no torchrun in this path, and NCCL has no collective timeout.** vLLM's `--nnodes` path is the `mp` executor. The 600 s is PyTorch's default `init_process_group` timeout for NCCL (1800 s for Gloo), settable only through `timeout=`, which vLLM exposes as `--distributed-timeout-seconds`. vLLM separately waits `VLLM_ENGINE_READY_TIMEOUT_S`, also 600 s.
- **The rendezvous flags are not "provably never read" at one node.** vLLM's executor picks a `file://` store unconditionally, and `init_distributed_environment` replaces it with `tcp://master_addr:master_port` only when `nnodes > 1` or `data_parallel_size > 1`. `--master-addr` is read at `nnodes=1` with `dp>1`, where we render loopback, which is the value that path would take anyway.

## Sources

| Tier | Source |
|---|---|
| Reference | `eugr/spark-vllm-docker`: `launch-cluster.sh`, `autodiscover.sh`, `docs/NETWORKING.md`, `docs/AGENT_RUNBOOK.md` |
| NVIDIA | [DGX Spark known issues](https://docs.nvidia.com/dgx/dgx-spark/known-issues.html), [Sync cluster assistant](https://docs.nvidia.com/sync/latest/cluster-assistant.html), [NCCL for three Sparks](https://build.nvidia.com/spark/nccl/three-sparks), [NCCL environment variables](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html), [`dgx-spark-playbooks`](https://github.com/NVIDIA/dgx-spark-playbooks) |
| Libraries | [NCCL](https://github.com/NVIDIA/nccl), [vLLM](https://github.com/vllm-project/vllm), [SGLang](https://github.com/sgl-project/sglang), [PyTorch `torch.distributed`](https://docs.pytorch.org/docs/stable/distributed.html) |
| Community | [6–8 node Spark forum thread](https://forums.developer.nvidia.com/t/6x-spark-setup/354399), [`mark-ramsey-ri/sglang-dgx-spark`](https://github.com/mark-ramsey-ri/sglang-dgx-spark), [`alexellis/glm-5.3-flash-4x-dgx-spark-switchless`](https://github.com/alexellis/glm-5.3-flash-4x-dgx-spark-switchless) |

Further reading: [Cluster evidence](design/cluster-evidence.md) records the findings behind §5 and §6, and the [topologies guide](guide/topologies.md) is the operator view.
