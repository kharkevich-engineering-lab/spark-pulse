# eBPF on the Spark kernels

The question behind the helper's probes ([#244](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/244)): does eBPF load on the kernels these nodes run, with the capabilities a helper is willing to hold, and do the probes we want attach? This page is the spike's record ([#246](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/246)). Cells marked **to be measured on hardware** need a live kernel and are filled in by running the commands under [Run it](#run-it).

## The matrix

The Spark columns are measured: `bpf_facts` as the operator and as root, and the compiled `bpf_hello` loader under the capability sets below, on both Sparks. The workstation column is `not run`. The x86_64 laptop column is a stand-in for it (#484): Manjaro, kernel 7.3.4-3-MANJARO, an RTX 4090 Laptop GPU and no ConnectX, measured the same way. The WSL2 column is that laptop under Windows (Ubuntu 24.04 on kernel 6.18.58.1-microsoft-standard-WSL2), measured the same way. Anything marked **to be measured on hardware** is an open item, not a result.

| | Spark, 6.17.0-1021-nvidia | Spark, 7.0.0-1019-nvidia | Workstation | x86_64 laptop, 7.3.4 | WSL2, 6.18.58.1-microsoft-standard |
|---|---|---|---|---|---|
| `/sys/kernel/btf/vmlinux` | 8.1-8.2 MB | 8.1-8.2 MB | not run | 6.6 MB | 6.0 MB |
| Module BTF | `mlx5_ib`, `ib_core`, `ib_uverbs` | `mlx5_ib`, `ib_core`, `ib_uverbs` | not run | none of these (no ConnectX) | none |
| `DEBUG_INFO_BTF`, `_MODULES` | `y` | `y` | not run | `y` | `y` |
| `BPF_SYSCALL`, `BPF_JIT`, `BPF_JIT_ALWAYS_ON`, `BPF_LSM` | `y` | `y` | not run | `y` | `y` |
| `KPROBES`, `UPROBE_EVENTS`, `FPROBE`, `PSI`, `CGROUP_BPF` | `y` | `y` | not run | `y` | `y`, except `FPROBE` `n` |
| cgroup | v2 | v2 | not run | v2 | v2 |
| Secure Boot | enabled | enabled | not run | disabled | not an EFI boot |
| Lockdown | integrity | integrity | not run | none | unknown (no `lockdown` file) |
| `kernel.unprivileged_bpf_disabled` | 2 | 2 | not run | 2 | 2 |
| `kernel.perf_event_paranoid` | 4 | 4 | not run | 2 | 2 |
| `kernel.kptr_restrict` | 1 | 1 | not run | 0 | 1 |
| `ulimit -l` (operator, over SSH) | unlimited | 15941652 KB | not run | 8192 KB (local session) | 65536 KB (local session) |
| `ulimit -l` (root run, the fixture's `memlock_ulimit`) | 15941900 KB | not run | not run | 8192 KB | 4089236 KB |
| `/sys/kernel/tracing` | 0755 root | **0700 root** | not run | **0700 root** | **0700 root** |
| A tracepoint's `id` file | 0440 root | 0440 root | not run | not readable through the 0700 directory | not readable through the 0700 directory |

Lockdown *integrity* blocks `bpf_probe_write_user` and allows kprobes and kernel reads, which is all the planned probes do. The unprivileged sysctls are irrelevant to a helper that holds capabilities, and they stop anything else on the node from loading a program.

## The candidate probes

Every tracepoint below read `present` in `bpf_facts` as root on both Sparks (and on the x86_64 laptop), and `unknown` as the operator (tracefs is root-only there); every `sym_*` kernel function read `present` by its exact name. `helper/tests/fixtures/bpf_probe_sample.txt` is the 6.17 Spark's root run, verbatim.

| Probe | Attach point | Spark 6.17 | Spark 7.0 | Workstation | x86_64 laptop | WSL2 |
|---|---|---|---|---|---|---|
| OOM kill | tracepoint `oom:mark_victim` (pid, comm, `total_vm`, anon/file/shmem rss, uid, pgtables, `oom_score_adj`) | tracepoint ok | tracepoint ok | not run | tracepoint ok | tracepoint ok |
| Direct reclaim stall | tracepoints `vmscan:mm_vmscan_direct_reclaim_begin` and `_end` | tracepoint ok | tracepoint ok | not run | tracepoint ok (attached and measured, below) | tracepoint ok (attached; no event in the window, below) |
| Memcg reclaim stall | tracepoint `vmscan:mm_vmscan_memcg_reclaim_begin` | tracepoint ok | tracepoint ok | not run | tracepoint ok | tracepoint ok |
| Compaction stall | tracepoints `compaction:mm_compaction_begin`, `_end`, `mm_compaction_try_to_compact_pages` | tracepoint ok | tracepoint ok | not run | tracepoint ok | tracepoint ok |
| `reg_mr` ENOMEM | `kretprobe:ib_umem_get` (exported, `ib_uverbs`), `kretprobe:mlx5_ib_reg_user_mr` (static, `mlx5_ib`), `mlx5_ib_reg_user_mr_dmabuf` | kprobe only | kprobe only | not run (a workstation without ConnectX has none of these: expect unavailable) | unavailable: `absent` (no ConnectX) | unavailable: `absent` (no ConnectX) |
| `reg_mr` via fexit | `fexit:ib_umem_get` | unavailable (module BTF carries no function entries) | unavailable | not applicable | not applicable | not applicable |
| `__mlx5_ib_reg_user_mr` | any | unavailable (inlined) | unavailable | not applicable | not applicable | not applicable |

### The `reg_mr` probe point

NCCL's `ibv_reg_mr` reaches the kernel as `ib_umem_get`, which pins the user pages, inside the driver's registration function. The detector is:

- function: `ib_umem_get` (primary) and `mlx5_ib_reg_user_mr` (the driver's own entry, which also catches failures that happen after the pin);
- attach type: **kretprobe**, with an entry kprobe on the same symbol that stores the requested length per thread and symbol (the two nest on one thread, so the key includes the symbol);
- filter: the return value is an `ERR_PTR` (a value in `-4095..-1` as unsigned); the program writes one record for those and nothing for a success.

A `kretprobe:ib_umem_get` filtered on an `ERR_PTR` return loaded on both kernels. It reads no struct field, only argument registers and the return value. This is what the helper's RDMA probe (`helper/ebpf/src/rdma.rs`) already does, and the measurement does not contradict it.

## Capabilities

Measured on both Sparks with the compiled loader (`bpf_hello`, a tracepoint program on `oom:mark_victim`), the bounding set cut with `setpriv` and the applied set read back from `/proc/self/status`:

| Who, with which set | `CapEff` / `CapBnd` | 6.17 | 7.0 | x86_64 laptop, 7.3.4 | WSL2, 6.18.58.1 |
|---|---|---|---|---|---|
| uid 0, `CAP_BPF` `CAP_PERFMON` `CAP_DAC_READ_SEARCH` | `0xc000000004` | loaded, attached (47 ms) | loaded, attached (43 ms) | loaded, attached (48 ms) | loaded, attached (37 ms) |
| uid 65534, `CAP_BPF` `CAP_PERFMON` | `0xc000000000` | loaded; **attach failed** reading the tracepoint's `id` (0440 root) | loaded; **attach failed**: tracefs not visible (`/sys/kernel/tracing` is 0700 root) | loaded; **attach failed**: `tracefs not found` (0700 root, as on 7.0) | loaded; **attach failed**: `tracefs not found` (0700 root) |
| uid 65534, `CAP_BPF` `CAP_PERFMON` `CAP_DAC_READ_SEARCH` | `0xc000000004` | loaded, attached (54 ms) | loaded, attached (45 ms) | loaded, attached (33 to 36 ms) | loaded, attached (29 to 31 ms) |

`CAP_SYS_RESOURCE` was not needed (no memlock error under either `ulimit -l`; the kernels account BPF memory to the memcg). The earlier bpftrace runs (uid 0) agree for kprobes.

**Conclusion.** Load needs `CAP_BPF` + `CAP_PERFMON`; **attaching a tracepoint needs `CAP_DAC_READ_SEARCH` as well**, because aya resolves the tracepoint through tracefs and the `id` file (and on 7.0 the directory itself) is root-only. The helper's set is therefore `CAP_BPF`, `CAP_PERFMON`, `CAP_DAC_READ_SEARCH`, as a non-root uid or as root with the bounding set cut; both were measured. Not measured: a kprobe through the compiled loader (only through bpftrace, as root).

`/proc/<pid>/root` of a vLLM engine process inside a container was refused (`Permission denied`) to uid 65534 with and without `CAP_DAC_READ_SEARCH`: crossing into another user's process root is a ptrace-access check, so a probe that wants a container's files reads them by another route or holds `CAP_SYS_PTRACE` (not measured).

**Cost.** Attached as uid 65534 to `vmscan:mm_vmscan_direct_reclaim_begin` for 60 s beside a serving vLLM engine: no direct reclaim happened in the window (`run_cnt` stayed empty with `bpf_stats_enabled=1`), and the loader process used 0.1% CPU. The per-event cost needs a window with reclaim in it; it stays open on the Sparks.

On the x86_64 laptop, as uid 65534 with `CAP_BPF` `CAP_PERFMON` `CAP_DAC_READ_SEARCH`, beside a vLLM engine under a request loop, with `bpftool` read 12 s into a 20 s attach:

| Tracepoint | `run_cnt` | ns per event | Loader CPU | Events the loader read |
|---|---|---|---|---|
| `vmscan:mm_vmscan_direct_reclaim_begin` | 76 (all from `podman` unpacking a 40 GB image at the time) | 1045 | 0.1% | 78 |
| `sched:sched_switch` (the program reads no field, so it attaches to any) | 1,487,435 (about 124,000 a second) | 237 | 0.2% | 326,726 (the ring buffer drops the rest) |

`/proc/<pid>/root` of the vLLM process was refused there too, with and without `CAP_DAC_READ_SEARCH`.

Under WSL2 on the same laptop (6.18.58.1-microsoft-standard-WSL2, rootful Docker), same uid and set, beside a vLLM engine under four parallel completions, read 33 s into a 35 s attach from the loader's own program fd in `/proc/<pid>/fdinfo` (no `bpftool` there; it is where `bpftool` reads the figures from): `sched:sched_switch` ran 819,943 times (about 24,900 a second) at 288 ns an event, the loader used 0.1% CPU and had read 486,206 events by the end (the ring buffer drops the rest); `vmscan:mm_vmscan_direct_reclaim_begin` attached and saw no event. `/proc/<pid>/root` of the engine was refused with and without `CAP_DAC_READ_SEARCH`. WSL's kernel is a full BPF kernel: the picture is the 7.0 Spark's, without the RDMA symbols.

## The toolchain decision

**aya (Rust loader and Rust eBPF programs), not libbpf-rs with C and CO-RE.**

Why:

- The helper is Rust and a glibc binary built on `ubuntu:22.04`; `scripts/check-helper-binary.sh` fails on a `libbpf` NEEDED entry. aya is pure Rust and adds none. libbpf-rs links libbpf (static or not) and needs clang for the programs, which is a second toolchain in every build.
- The BPF objects are built once in CI and embedded (`scripts/build-helper-ebpf.sh`, `helper/ebpf/`); nothing is compiled on a node, whichever candidate is chosen.
- The cost is real and is accepted: the eBPF crate needs a pinned nightly with `rust-src` and `bpf-linker` (a pinned prebuilt binary in CI, verified by digest).

**Which probes need a struct field offset rather than a tracepoint argument or a return value.** Two do:

| Probe | What it reads | Why |
|---|---|---|
| OOM victim's cgroup | `task->cgroups->dfl_cgrp->kn->id` (six members: `task_struct.pid`, `.tgid`, `.cgroups`, `css_set.dfl_cgrp`, `cgroup.kn`, `kernfs_node.id`) | the raw tracepoint hands over the victim's `task_struct`, which the formatted record does not carry |
| Reclaim and compaction stalls | `task_struct.flags` (to skip kernel threads, `PF_KTHREAD`) | the tracepoints do not say who stalled |

The issue's rule was "if more than one probe needs an offset, recommend libbpf-rs". **That rule is amended here, on purpose, and the decision stays aya.** The rule exists because aya cannot emit CO-RE field relocations, so without help every offset would be a hard-coded guess per kernel. That is not the situation: the helper reads the offsets from the running kernel's own BTF in userspace (`helper/src/ebpf/btf.rs`, one small reader, tested) and hands them to the program as globals before load, and a program given none does nothing and the helper falls back to `/proc/<pid>/cgroup`. With that in place, the count that matters is not "more than one probe" but what the offsets are:

- **aya is fine** while every offset is a plain member of a named struct, reached by a short fixed chain (the victim walk is six reads), with no bitfields and no member inside an anonymous union. Seven offsets in two probes meet that.
- **Switch that probe set to libbpf-rs** (clang C with CO-RE, a second toolchain) when one needs a bitfield, an anonymous-union member, a type whose layout the userspace reader cannot name, or a chain long enough that passing the offsets stops being readable.

The other candidates (the formatted OOM record, tracepoint `order` fields, the `reg_mr` return value) need none.

### Build cost

Measured building the helper's four BPF objects in `ubuntu:22.04` under podman on arm64 (`nightly-2026-12-07`, `rust-src`, `bpf-linker` 0.13.0, `cargo build --release --locked --target bpfel-unknown-none -Z build-std=core`, toolchain installation excluded):

| | |
|---|---|
| Build of `oom`, `reclaim`, `rdma` and `hello` | 7 s |
| `hello.bpf.o` | 2,280 bytes |
| `oom.bpf.o` | 6,984 bytes |
| `reclaim.bpf.o` | 7,032 bytes |
| `rdma.bpf.o` | 3,272 bytes |

The objects carry BTF (`debug = 2`) and the three production objects (`oom`, `reclaim`, `rdma`) are embedded in the helper: about 17 KB (6,984 + 7,032 + 3,272 bytes). `hello` is the spike's own and is not embedded. The same numbers on a `ubuntu-24.04-arm` runner, and the loader's size increase over a helper built without aya (the `helper-release-build` job's binary sizes), are **to be read from CI** (no Spark is involved): the `helper-ebpf` job's duration is the first, and the second is the difference between `spark-pulse-helper` builds with and without the `aya` dependency.

## Run it

Two Rust examples live in `helper/examples/` (no shell is needed on a node); the second also needs the BPF object.

### 1. The facts: `bpf_facts`

Read-only, one `key=value` per line, never an empty value (`unknown` when a file is not readable to that user). Run it as an ordinary user on each host, the workstation included:

```sh
cd helper && cargo run --release --example bpf_facts | tee ../ebpf-$(hostname).txt
```

The keys are the matrix columns; `helper/tests/bpf_probe_output.rs` parses a committed sample (`helper/tests/fixtures/bpf_probe_sample.txt`) into a struct with a field per column and checks the sample against the example's own key lists, so the output and this table cannot drift. The committed sample is a real run (the 6.17 Spark, as root). A kernel function the compiler renamed (`ib_umem_get.isra.0`) reads `renamed:<name>`, not `absent`: a probe attaches by the name the kernel has. `unknown` on a tracepoint or symbol means tracefs or `/proc/kallsyms` was root-only: rerun it with `sudo`.

### 2. The loader: `bpf_hello`

`helper/ebpf/src/hello.rs` is a tracepoint program on `oom:mark_victim` that pushes `{pid, tid, cgroup_id, comm}` of the current task into a `RingBuf`. `helper/examples/bpf_hello.rs` loads it from a path, attaches it, and prints `uid=`, then `loaded=true` once the verifier has accepted the program, `attached=<category>:<name>`, `load_attach_ms=` (load and attach together) and each event, ending with `events=`. A failure names `stage=` and `error=`; `loaded=false` is printed only when the load itself failed.

Build the object (the object does not depend on the architecture; `./scripts/build-helper-ebpf.sh` needs the pinned nightly and `bpf-linker`, or run it in an `ubuntu:22.04` container with podman as CI does) and the loader:

```sh
./scripts/build-helper-ebpf.sh
cd helper && cargo build --release --example bpf_hello && cd ..
```

Copy both into a world-readable directory first: the non-root uid cannot traverse a 0750 home directory, and the run would fail with `EACCES` before it tested anything.

```sh
T=$(mktemp -d /tmp/bpf-spike.XXXXXX) && chmod 755 "$T"
cp helper/target/release/examples/bpf_hello helper/ebpf/prebuilt/hello.bpf.o "$T"/
chmod 755 "$T"/bpf_hello && chmod 644 "$T"/hello.bpf.o
```

Run it **as root with the bounding set actually cut** (a plain `capsh --caps=...+eip` does not remove the others from the bounding set, so the shell it execs would regain all of them):

```sh
sudo setpriv --bounding-set=-all,+bpf,+perfmon,+dac_read_search \
  --inh-caps=-all,+bpf,+perfmon,+dac_read_search \
  "$T"/bpf_hello "$T"/hello.bpf.o 5
```

Then as a **non-root uid holding only `CAP_BPF` and `CAP_PERFMON`**:

```sh
sudo setpriv --reuid=65534 --regid=65534 --clear-groups \
  --bounding-set=-all,+bpf,+perfmon \
  --inh-caps=-all,+bpf,+perfmon --ambient-caps=-all,+bpf,+perfmon \
  "$T"/bpf_hello "$T"/hello.bpf.o 5
```

Confirm the set that really applied, from inside: `setpriv ... grep Cap /proc/self/status` in place of the loader prints the `CapEff` and `CapBnd` lines; paste those too. Add `cap_sys_resource` only if the load fails with a memlock error, and say so.

A quiet node prints `events=0`, which still proves load and attach.

### 3. What a kprobe and `/proc/<pid>/root` need, and the CPU cost

During a vLLM run, attach the same object to a busy tracepoint as the non-root uid, with the set the helper holds (without `CAP_DAC_READ_SEARCH` the attach fails, as the table above shows, and there is nothing to measure; the program reads no tracepoint field, so it attaches to any):

```sh
sudo sysctl kernel.bpf_stats_enabled=1
sudo setpriv --reuid=65534 --regid=65534 --clear-groups --bounding-set=-all,+bpf,+perfmon,+dac_read_search \
  --inh-caps=-all,+bpf,+perfmon,+dac_read_search --ambient-caps=-all,+bpf,+perfmon,+dac_read_search \
  "$T"/bpf_hello "$T"/hello.bpf.o 60 vmscan mm_vmscan_direct_reclaim_begin &
sleep 30; sudo bpftool prog show --json | jq '.[] | select(.name=="hello") | {run_cnt, run_time_ns}'
wait; sudo sysctl kernel.bpf_stats_enabled=0
```

`run_time_ns / run_cnt` is the per-event cost and `run_cnt` over the elapsed seconds the event rate. For a container process's `/proc/<pid>/root`, as the same uid and set: `setpriv ... ls /proc/$(pgrep -f 'vllm serve' | head -1)/root/` and note the error, if any.

### What to paste back

For each host (both Sparks and the workstation): the whole `bpf_facts` output; both `bpf_hello` runs, including `uid=`, `loaded=`, `attached=`, `stage=`, `error=`, `load_attach_ms=` and `events=`, and the `CapEff`/`CapBnd` lines; the `bpftool` figures with the window and the loader's `top` CPU for the vLLM run; and whether the `/proc/<pid>/root` listing errored.

## Not here

Production probes ([#255](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/255)-[#257](https://github.com/kharkevich-engineering-lab/spark-pulse/issues/257)), the helper server, uprobes on libcuda or libnccl, and TCP retransmit tracing (the fabric is RoCE and bypasses TCP) are out of scope.
