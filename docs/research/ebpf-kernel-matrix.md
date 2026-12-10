# eBPF on the Spark kernels

The question behind the helper's probes ([#244](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/244)): does eBPF load on the kernels these nodes run, with the capabilities a helper is willing to hold, and do the probes we want attach? This page is the spike's record ([#246](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/246)). Cells marked **to be measured on hardware** need a live kernel and are filled in by running the commands under [Run it](#run-it).

## The matrix

The Spark columns were measured read-only on both Sparks. The workstation column is not measured yet.

| | Spark, 6.17.0-1021-nvidia | Spark, 7.0.0-1019-nvidia | Workstation |
|---|---|---|---|
| `/sys/kernel/btf/vmlinux` | 8.1-8.2 MB | 8.1-8.2 MB | to be measured on hardware |
| Module BTF | `mlx5_ib`, `ib_core`, `ib_uverbs` | `mlx5_ib`, `ib_core`, `ib_uverbs` | to be measured on hardware |
| `DEBUG_INFO_BTF`, `_MODULES` | `y` | `y` | to be measured on hardware |
| `BPF_SYSCALL`, `BPF_JIT`, `BPF_JIT_ALWAYS_ON`, `BPF_LSM` | `y` | `y` | to be measured on hardware |
| `KPROBES`, `UPROBE_EVENTS`, `FPROBE`, `PSI`, `CGROUP_BPF` | `y` | `y` | to be measured on hardware |
| cgroup | v2 | v2 | to be measured on hardware |
| Secure Boot | enabled | enabled | to be measured on hardware |
| Lockdown | integrity | integrity | to be measured on hardware |
| `kernel.unprivileged_bpf_disabled` | 2 | 2 | to be measured on hardware |
| `kernel.perf_event_paranoid` | 4 | 4 | to be measured on hardware |
| `kernel.kptr_restrict` | 1 | 1 | to be measured on hardware |
| `ulimit -l` | to be measured on hardware | to be measured on hardware | to be measured on hardware |

Lockdown *integrity* blocks `bpf_probe_write_user` and allows kprobes and kernel reads, which is all the planned probes do. The unprivileged sysctls are irrelevant to a helper that holds capabilities, and they stop anything else on the node from loading a program.

## The candidate probes

| Probe | Attach point | Spark 6.17 | Spark 7.0 | Workstation |
|---|---|---|---|---|
| OOM kill | tracepoint `oom:mark_victim` (pid, comm, `total_vm`, anon/file/shmem rss, uid, pgtables, `oom_score_adj`) | tracepoint ok | tracepoint ok | to be measured on hardware |
| Direct reclaim stall | tracepoints `vmscan:mm_vmscan_direct_reclaim_begin` and `_end` | tracepoint ok | tracepoint ok | to be measured on hardware |
| Memcg reclaim stall | tracepoint `vmscan:mm_vmscan_memcg_reclaim_begin` | tracepoint ok | tracepoint ok | to be measured on hardware |
| Compaction stall | tracepoints `compaction:mm_compaction_begin`, `_end`, `mm_compaction_try_to_compact_pages` | tracepoint ok | tracepoint ok | to be measured on hardware |
| `reg_mr` ENOMEM | `kretprobe:ib_umem_get` (exported, `ib_uverbs`), `kretprobe:mlx5_ib_reg_user_mr` (static, `mlx5_ib`), `mlx5_ib_reg_user_mr_dmabuf` | kprobe only | kprobe only | to be measured on hardware (a workstation without ConnectX has none of these: expect unavailable) |
| `reg_mr` via fexit | `fexit:ib_umem_get` | unavailable (module BTF carries no function entries) | unavailable | not applicable |
| `__mlx5_ib_reg_user_mr` | any | unavailable (inlined) | unavailable | not applicable |

### The `reg_mr` probe point

NCCL's `ibv_reg_mr` reaches the kernel as `ib_umem_get`, which pins the user pages, inside the driver's registration function. The detector is:

- function: `ib_umem_get` (primary) and `mlx5_ib_reg_user_mr` (the driver's own entry, which also catches failures that happen after the pin);
- attach type: **kretprobe**, with an entry kprobe on the same symbol that stores the requested length per thread and symbol (the two nest on one thread, so the key includes the symbol);
- filter: the return value is an `ERR_PTR` (a value in `-4095..-1` as unsigned); the program writes one record for those and nothing for a success.

A `kretprobe:ib_umem_get` filtered on an `ERR_PTR` return loaded on both kernels. It reads no struct field, only argument registers and the return value. This is what the helper's RDMA probe (`helper/ebpf/src/rdma.rs`) already does, and the measurement does not contradict it.

## Capabilities

Measured on both Sparks as uid 0 with the bounding set cut down:

| Set | Tracepoint program | kprobe / kretprobe program |
|---|---|---|
| `CAP_BPF`, `CAP_PERFMON`, `CAP_DAC_READ_SEARCH` | loaded and ran | loaded and ran |
| `CAP_BPF`, `CAP_PERFMON` | to be measured with the compiled loader (the bpftool-based attempt failed only because bpftrace could not read a header) | loaded |

`CAP_SYS_RESOURCE` is not needed: the kernels account BPF memory to the memcg, so `RLIMIT_MEMLOCK` is not the gate it was before 5.11.

**The minimal set that loaded a program is `CAP_BPF` + `CAP_PERFMON`** for the kprobe program; `CAP_DAC_READ_SEARCH` was in the set that also covered the tracepoint program and is what reading another process's `/proc/<pid>/root` and cgroup files needs. The same set, held by a *non-root uid* and loaded by the compiled aya loader, is the open item: **to be measured on hardware** (commands below). What a kprobe needs beyond that, and whether reading `/proc/<pid>/root` of a container process works under that set, are measured in the same run.

## The toolchain decision

**aya (Rust loader and Rust eBPF programs), not libbpf-rs with C and CO-RE.**

Why:

- The helper is Rust and a glibc binary built on `ubuntu:22.04`; `scripts/check-helper-binary.sh` fails on a `libbpf` NEEDED entry. aya is pure Rust and adds none. libbpf-rs links libbpf (static or not) and needs clang for the programs, which is a second toolchain in every build.
- The BPF objects are built once in CI and embedded (`scripts/build-helper-ebpf.sh`, `helper/ebpf/`); nothing is compiled on a node, whichever candidate is chosen.
- The cost is real and is accepted: the eBPF crate needs a pinned nightly with `rust-src` and `bpf-linker` (a pinned prebuilt binary in CI, verified by digest).

**Which probes need a struct field offset rather than a tracepoint argument or a return value.** The issue's rule is that more than one is a reason for libbpf-rs. Two do:

| Probe | What it reads | Why |
|---|---|---|
| OOM victim's cgroup | `task->cgroups->dfl_cgrp->kn->id` (six member offsets: `task_struct.pid`, `.tgid`, `.cgroups`, `css_set.dfl_cgrp`, `cgroup.kn`, `kernfs_node.id`) | the raw tracepoint hands over the victim's `task_struct`, which the formatted record does not carry |
| Reclaim and compaction stalls | `task_struct.flags` (to skip kernel threads, `PF_KTHREAD`) | the tracepoints do not say who stalled |

The other candidates (the formatted OOM record, tracepoint `order` fields, the `reg_mr` return value) need none. aya cannot emit CO-RE field relocations from Rust, so the helper reads those offsets from the running kernel's own BTF in userspace (`helper/src/ebpf/btf.rs`) and passes them to the program as globals before load; with no offset the program does nothing and the helper falls back to `/proc/<pid>/cgroup`. That is seven offsets in total, one small reader, and a tested fallback. The decision is therefore **aya, and the rule is revisited if a probe needs a field reached through more than a short, fixed chain or one that is a bitfield**, because that is where userspace offset passing stops being honest and libbpf's CO-RE earns its toolchain.

### Build cost

Measured building the helper's four BPF objects in `ubuntu:22.04` under podman on arm64 (`nightly-2026-12-07`, `rust-src`, `bpf-linker` 0.13.0, `cargo build --release --locked --target bpfel-unknown-none -Z build-std=core`, toolchain installation excluded):

| | |
|---|---|
| Build of `oom`, `reclaim`, `rdma` and `hello` | 7 s |
| `hello.bpf.o` | 2,280 bytes |
| `oom.bpf.o` | 6,984 bytes |
| `reclaim.bpf.o` | 7,032 bytes |
| `rdma.bpf.o` | 3,272 bytes |

The objects carry BTF (`debug = 2`) and are embedded in the helper, so the size cost of the BPF programs in the helper binary is their sum, about 20 KB. The same numbers on a `ubuntu-24.04-arm` runner, and the loader's size increase over a helper built without aya (the `helper-release-build` job's binary sizes), are to be read from CI: the `helper-ebpf` job's duration is the first, and the second is the difference between `spark-pulse-helper` builds with and without the `aya` dependency (**to be measured on hardware** only in the sense of a CI run; no Spark is involved).

## Run it

Two programs live in `helper/examples/`; neither needs a build for the first.

### 1. The facts: `bpf_probe.sh`

Plain POSIX shell, read-only, one `key=value` per line. Run it as an ordinary user on each host, the workstation included:

```sh
sh helper/examples/bpf_probe.sh | tee ebpf-$(hostname).txt
```

The keys are the matrix columns; `helper/tests/bpf_probe_output.rs` parses a committed sample (`helper/tests/fixtures/bpf_probe_sample.txt`) into a struct with a field per column, so the script and this table cannot drift. A value of `unknown` means the file was not readable to that user (tracefs and `/proc/kallsyms` on a locked-down kernel): rerun that line as root.

### 2. The loader: `bpf_hello`

`helper/ebpf/src/hello.rs` is a tracepoint program on `oom:mark_victim` that pushes `{pid, tid, cgroup_id, comm}` of the current task into a `RingBuf`. `helper/examples/bpf_hello.rs` loads it, attaches it, prints the load time and every event. It reads the object from a path, so building the example needs no BPF toolchain.

Build the object (any arm64 or x86-64 machine with podman; the object is architecture independent) and the loader (on the node, `cargo` 1.85 or later):

```sh
./scripts/build-helper-ebpf.sh        # needs nightly + bpf-linker; or run it inside the ubuntu:22.04 container as CI does
cd helper && cargo build --release --example bpf_hello
```

Run it as root with the capability set the helper would hold, then as a non-root uid with only `CAP_BPF` and `CAP_PERFMON`:

```sh
# as root, bounding set cut to the set under test
sudo capsh --caps="cap_bpf,cap_perfmon,cap_dac_read_search+eip" -- -c \
  'helper/target/release/examples/bpf_hello helper/ebpf/prebuilt/hello.bpf.o 5'

# non-root uid holding only CAP_BPF and CAP_PERFMON
sudo capsh --caps="cap_bpf,cap_perfmon,cap_setpcap,cap_setuid,cap_setgid+eip" \
  --keep=1 --user=nobody --addamb=cap_bpf,cap_perfmon -- -c \
  'helper/target/release/examples/bpf_hello helper/ebpf/prebuilt/hello.bpf.o 5'
```

(`--user=nobody` with `--keep=1` keeps the capabilities across the uid change; if `capsh --addamb` is not available on the node, `setpriv --reuid=65534 --regid=65534 --clear-groups --inh-caps=+bpf,+perfmon --ambient-caps=+bpf,+perfmon --bounding-set=-all,+bpf,+perfmon` is the equivalent.) Add `cap_sys_resource` only if the load fails with a memlock error, and say so.

Provoke an event only on a node that can take it: the program prints `events=0` on a quiet node, which still proves load and attach.

### 3. What a kprobe and `/proc/<pid>/root` need, and the CPU cost

With the loader as the non-root uid above, attach the same object to a busy tracepoint during a vLLM run (the program reads no tracepoint field, so it attaches to any):

```sh
sudo sysctl kernel.bpf_stats_enabled=1
sudo capsh ... -- -c 'helper/target/release/examples/bpf_hello helper/ebpf/prebuilt/hello.bpf.o 60 vmscan mm_vmscan_direct_reclaim_begin' &
sudo bpftool prog show --json | jq '.[] | select(.name=="hello") | {run_cnt, run_time_ns}'
sudo sysctl kernel.bpf_stats_enabled=0
```

`run_time_ns / run_cnt` is the per-event cost and `run_cnt` over the window the event rate. For a container process's `/proc/<pid>/root`, as the same uid: `ls /proc/$(pgrep -f 'vllm serve' | head -1)/root/` and note the error, if any (`CAP_DAC_READ_SEARCH` and `CAP_SYS_PTRACE` are the usual answers).

### What to paste back

For each host (both Sparks and the workstation): the whole output of `bpf_probe.sh`; the output of both `bpf_hello` runs above, including the `loaded=`, `stage=`, `error=`, `load_ms=` and `events=` lines; the `uname -r`; and, for the vLLM run, the `bpftool prog show` figures with the event rate and the `top` CPU of the loader. Paste them into the workstation column and the capability table above.

## Not here

Production probes ([#255](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/255)-[#257](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/257)), the helper server, uprobes on libcuda or libnccl, and TCP retransmit tracing (the fabric is RoCE and bypasses TCP) are out of scope.
