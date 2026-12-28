---
title: 'Host telemetry: NVML and eBPF'
description: What a node reports about its GPU and kernel, where each reading comes from, and what happens when it cannot be read.
---

What a node reports about its GPU and its kernel beyond `/proc`, where each reading comes from, and what happens when it cannot be read. The readers are the helper's NVML sensor and its `serve` unit's eBPF probes ([the privileged helper](helper.md)). The agent asks them, and the control plane stores what they say.

## Unknown is not zero

Every measurement in the agent protocol is optional, and this rule holds at every layer:

- **A field the device does not support is absent.** The sensor leaves it out, the API returns `null` and the node page draws no row. A GB10 has no memory clock, so the page never shows "0 MHz".
- **A reader that is missing is named.** If NVML does not answer, `gpu_source` says `nvidia-smi` or `none`, with the reason in `gpu_source_detail`. If the `serve` unit is not running, the stall series reads *unavailable* with the unit's state, never a flat line at zero.
- **A probe that could not attach is unavailable, not quiet.** An empty Events list from a node whose probes are attached means nothing happened. From a node without them it means nothing is known, and the page says so.
- **A counter that goes backwards** (an engine or node restart) is `null` for that interval with `counter_reset`, never a negative rate.

## The GPU, on a Mac

`gpu_source` is `iokit`. The node page shows utilization, the GPU memory in use against the working set Metal recommends, the wired limit (which **Change** sets, when the node's helper runs), and each process's share of the GPU's time. It also shows the GPU's power, from macOS's own energy counter, and the thermal state (normal, slightly warm, hot or very hot): macOS gives a temperature only to root. With the privileged helper it also shows the GPU's clock against its fastest state, which `powermetrics` gives only to root; without it the page says why there is none. CPU power is not shown: on an M6 with macOS 27, `powermetrics` itself answers 0 mW for a CPU at full load. Memory pressure is the kernel's own level: normal, warning or critical.

## The GPU, through NVML

`spark-pulse-helper gpu-sensor` runs as the agent's own user and loads `libnvidia-ml.so.1` at run time. The agent asks it first on every stats poll and falls back to `nvidia-smi` on any failure (`helper/src/sensor.rs`, `agent/src/executor/gpu_sensor.rs`).

### Support matrix

Measured on both Sparks (GB10: driver 580.159.03 and 580.173.02, CUDA 13.0, compute capability 12.1) and on an RTX 4090 laptop (driver 620.70.06, compute capability 8.9), natively and under WSL2 (the Windows driver). On the GB10, user and root gave the same answer for every call, so no call the sensor makes needs root. The [NVML support matrix](../research/nvml-support-matrix.md) has the raw record and the fixtures. A discrete Blackwell card has not been measured, and neither has an RTX 3060.

| Reading | GB10 | What the node page does |
|---|---|---|
| Name, UUID, architecture, compute capability | ok | shown |
| Utilization, temperature, power draw | ok | shown |
| Total energy counter | ok | shown |
| Graphics, SM and video clocks, and their maxima | ok | shown (maxima read once per NVML handle) |
| Memory clock | NotSupported | no row |
| Memory totals (v1, v2, BAR1) | NotSupported | node memory comes from `/proc/meminfo` instead |
| Power limit, enforced limit | NotSupported | no row |
| Fan speed | no fan | no row |
| Performance state | ok (P0 under load, P8 idle) | shown |
| Clocks-event (throttle) reasons | ok | a chip and a finding per fault: power cap, thermal, power brake, hardware slowdown; `idle` is not a fault |
| ECC mode and counters | NotSupported | no row |
| PCIe link | answers 1 / x1, which means nothing | shown only for a GPU whose memory NVML reports, so never on a GB10 |
| Compute processes with `usedGpuMemory` per pid | ok | the per-process figure; agrees with `nvidia-smi --query-compute-apps` within 1 MiB |
| Process utilization | NotFound | not used |
| Xid, PState and clock events | ok, one type per registration | `gpu.xid` and `gpu.throttle` events |
| ECC events | NotSupported | not registered |
| Driver and CUDA driver version | ok | shown |

**The RTX 3060 column is pending.** The workstation has not been measured yet, and its fixtures and the `WORKSTATION` simulation profile's NVML fields come with #484.

### CPU use and the hottest sensor

The agent reads both without root, with the `load` and `gpus` sections of `GetNodeStats`.

| Reading | Source | Notes |
|---|---|---|
| CPU use, all cores | `/proc/stat` (Linux), `host_processor_info` (macOS) | percent of the time the cores could have worked, over the interval since the agent's previous read |
| Busiest core | the same counters, per core | the use of the most loaded core over the same interval; the kernel moves work between cores, so it is a reading of the node, not of one program |
| Hottest sensor, with its zone | `/sys/class/thermal/thermal_zone*/{type,temp}`, and `coretemp`, `k10temp`, `zenpower` and `cpu_thermal` in `/sys/class/hwmon` | the highest of them; a GB10 has seven `acpitz` zones, and its GPU reading is said to sit 7 to 17 C below the hottest. A Mac publishes none a program that is not root can read, so it sends none |

Unknown is never 0. A percentage is absent for the first read, for a counter that went backwards, and when a core appeared or vanished between two reads. A sensor reading of 0, below zero or above 125 C is absent. `iowait` is idle time, so it is not counted as busy; `steal` is. Two reads less than a second apart share one answer, so the live page and the history sampler do not disturb each other. An agent older than the fields leaves them unset and the page shows nothing. `load_average_1m` is absent, not 0, when it could not be read.

The node page's CPU tile shows the total and "busiest core N%"; the Temperature tile keeps the GPU figure and says "hottest sensor N C" beneath it. History keeps both CPU readings and the hottest sensor for the same hour as the GPU.

A steady poll of every field costs 2 to 3 ms on a GB10, against 21 to 25 ms for one `nvidia-smi` fork.

Under WSL2 the driver registers no event type, so the Events list says GPU errors are not being watched, and the process list is empty: per-process GPU memory is not available there.

### GPU events

The sensor's event watcher registers `XidCriticalError`, `PState` and `Clock` one type at a time on every GPU. A GB10 refuses the combined mask because ECC events are not supported. An Xid is always an event (`gpu.xid`, the code in `detail.xid`). A pstate or clock change is recorded as `gpu.throttle` only when it comes with a throttle reason that is a fault. A power cap alone at an idle P-state (P8 or above) is not one. The same faults coming back within 60 s of clearing are the same change, not a new event. If the watcher is not watching (no helper binary beside the agent, NVML did not start, a refused registration, a wait that hung), the node's Events list says GPU errors are not being watched, with the reason (`sources` on `GET /api/nodes/{id}/events`, the `sensor` source).

The doctor's `gpu-xid` check (full tier) reads the same stored `gpu.xid` events together with the kernel log the agent reads itself (`journalctl -k`), and counts two sightings of one code within a minute once. Critical Xids (48, 62, 64, 79, 95, 119, 120, 140) are `broken`, 94 (a contained memory error) is a warning with its own hint, the rest warn. A kernel log the agent may not read, with no stored event to go by, is `unknown`.

## The kernel, through eBPF

The helper's `serve` unit loads three BPF objects with `aya`. They are built in CI with a pinned toolchain (`scripts/build-helper-ebpf.sh`) and embedded in the binary, and nothing is compiled on a node. Each probe is gated and reported on its own. A probe that cannot attach is listed in the unit's `Hello.unavailable` with the reason and never stops the unit. A probe that floods (over 200 events a second for 10 s) is detached and reported the same way.

| Probe | Capability | Attaches to | Produces |
|---|---|---|---|
| OOM kill | `ebpf.oom` | tracepoint `oom:mark_victim`, plus a raw tracepoint for the victim's cgroup | `mem.oom_kill`, naming the victim and its container (the allocator is `detail.trigger_pid`) |
| Reclaim and compaction stalls | `ebpf.reclaim` | `vmscan:mm_vmscan_direct_reclaim_begin`/`_end`, `compaction:mm_compaction_begin`/`_end` and `mm_compaction_try_to_compact_pages` | a per-container histogram read every 5 s into a 60 s window (`ReadStallSummaries`); a single stall of at least `memory.stall_event_ms` is also a `mem.reclaim_stall` event |
| RDMA registration failure (experimental) | `ebpf.rdma` | kprobe/kretprobe on `ib_umem_get` and `mlx5_ib_reg_user_mr`, only for symbols the kernel's BTF names and only on a host with RoCE links | `net.rdma_reg_mr_failed` with errno and length |

The reclaim probe aggregates in the kernel: it never writes one ring record per stall. `memory.stall_event_ms` (Settings → Nodes → Advanced, default 500, 100 to 60000) is passed into the object at run time. When the compaction tracepoints cannot attach, compaction is reported as unavailable beside real reclaim figures. The RDMA event is the symptom of a `reg_mr` ENOMEM, not its cause. On the cluster that produced it, the cause was a kernel bug, so the event is evidence for the doctor.

Each kill, stall and registration failure that the managed-container list attributes to a run is also published on that run's timeline. Stalls are collapsed to one entry per container per minute.

### Kernel requirements

Measured on the Spark kernels 6.17.0-1021-nvidia and 7.0.0-1019-nvidia ([eBPF on the Spark kernels](../research/ebpf-kernel-matrix.md)):

- **BTF.** `/sys/kernel/btf/vmlinux` and module BTF (`DEBUG_INFO_BTF`, `DEBUG_INFO_BTF_MODULES`). The OOM probe's cgroup walk reads its member offsets from the running kernel's BTF. Without BTF it falls back to `/proc/<pid>/cgroup`.
- **Config.** `BPF_SYSCALL`, `BPF_JIT`, `KPROBES`, `PSI`, `CGROUP_BPF`, and cgroup v2.
- **Capabilities.** `CAP_BPF` and `CAP_PERFMON` to load, plus `CAP_DAC_READ_SEARCH` to attach a tracepoint, because tracefs and each tracepoint's `id` file are root-only on these kernels. `CAP_SYS_RESOURCE` was not needed.
- **Lockdown.** Secure Boot with lockdown *integrity* allows every probe here. Lockdown blocks only `bpf_probe_write_user`, which none of them uses.
- **Not usable.** `fexit` on `ib_umem_get` (module BTF carries no function entries) and `__mlx5_ib_reg_user_mr` (inlined).

## The fabric's traffic

With `fabric` in `GetNodeStats.include` the agent reads each RoCE port's cumulative byte counters from sysfs (`facts.rs`, `fabric_stats`): no root, no process, about 1 ms a file.

RDMA bypasses the network stack, so the interface's `statistics/tx_bytes` does not see it, and the HCA's `port_xmit_data` counts RDMA only, in 4-byte words. The port's traffic is the sum. Measured on a Spark under load (2026-12-26): over two seconds `port_xmit_data` × 4 grew by 899.9 MB and the driver's own `tx_vport_rdma_unicast_bytes` by 900.3 MB, while the interface's counter hardly moved. Both PCIe halves of one ConnectX port are devices of their own, and their traffic on the one cable adds up.

The control plane differences the counters every ten seconds into Gbit/s, timed by the node's own uptime at the read so a slow answer does not distort the rate. A counter that went backwards, a silence, or a count that could not be read is an unknown rate, never zero. An agent older than the field sends no `fabric`, and the page asks for its update.

## The memory guard

Two threads of the agent (`executor/guard.rs`), and the line between them is the design.

**The guard's thread** keeps `/proc/meminfo`, `/proc/pressure/memory` and `/proc/vmstat` open and reads them with `pread` into buffers allocated once. It samples every second, and five times a second while `MemAvailable` is under 8 GiB. After it has started it allocates nothing, takes no lock, scans no process, logs nothing and writes no file: its state is atomics, and it hands a fixed-size record (one sample a second, and each verdict) to a preallocated ring of atomics. A full ring drops the newest record and counts it; the guard never waits. What it reads and writes (its buffers, the rings, 128 KiB of its stack, pre-faulted) is `mlock`ed, and `locked` in the answer is true only when all of that was. `locked: false` means the kernel refused to lock the guard's pages: the agent raises its soft `RLIMIT_MEMLOCK` to the hard limit's room (1 MiB is enough; about 205 KB are used) and never lowers either, so a hard limit under that is the cause. The agent's unit is left as it is, because `LimitMEMLOCK=1M` would also lower a higher limit the unit inherits; on such a node set `LimitMEMLOCK=infinity` (or at least `1M`) in a drop-in for the agent's unit and restart it. The guard still works unlocked, and says so. The program's code is not locked: under extreme pressure its pages can still be evicted, which is why a thread that stops ticking is reported (`stalled`, after 10 s).

**The writer's thread** is an ordinary one. It keeps the series, builds the events, finds the biggest process, logs and writes the files, and may wait on a disk as long as it likes. Nothing waits for it.

| | |
|---|---|
| Floor | 2.5% of `MemTotal`, at least 3 GiB and never more than 10% of it (an 8 GB PC: 0.8 GB) |
| Warn | `MemAvailable` under the floor for 15 s, at least three observed low samples, and (PSI `full avg10` at least 5, or at least 1000 pages/s read back from swap over the last ~5 s) |
| Clear | `MemAvailable` at 1.5 times the floor, or nothing pressing for 5 minutes (then the page no longer says memory is short) |
| Unknown | a late tick keeps the time already counted, counts the gap and adds no evidence; a gap alone never warns. A missed read, no PSI reading, a window under 3 s, a `pswpin` that goes backwards: never a trigger |
| Not watched | no `/proc/pressure/memory`; a file that stops answering for three ticks (`psi=0` gives `EOPNOTSUPP`), said with the file; macOS. Never `MemAvailable` alone |

Every warn leaves its series on the node. A warn is an event once per 30 minutes of the guard's own clock (a wall clock that steps back cannot silence it), unless it is clearly worse than the one reported (10% less available memory or more: `worse_than_reported_bytes`); the others are counted (`suppressed_warns` in the next event, and `more_warns` with `last_warn_unix_ms` in the fact, which the node page shows as "N more since"). Events come from the source `guard`: `mem.guard_warn`, and in stop mode `mem.guard_stop` and `mem.guard_kill` (severity 3: `signal`, `outcome` (SIGTERM: `sent`, `write_failed`, `no_target`; SIGKILL: `exited`, `not_exited`, said after the guard looked for ten seconds), `why` (`short_held`, `falling_fast`; for a kill `under_half_gib`, `stalled_on_memory`, `did_not_exit`, `still_falling`), the numbers of the warn, and for a run `container`, `container_name`, `deployment`, `rank`, `generation`, `held_bytes`, `growth_bytes`, `explained_bytes`, `gpu_known`, `loading`; for no target `reason` `no_run_to_stop`, `top_not_ours` (what else grew exceeds the run's growth; `foreign_growth_bytes`, and the biggest process's `pid`, `comm`, `top_rss_bytes`), or `foreign_gpu_unknown` (a process that is not ours holds GPU memory NVML will not size) or `growth_unexplained` (`explained_bytes`, `drop_bytes`, `needed_bytes`)), and `mem.guard_warn` (severity 2, with `avail_bytes`, `total_bytes`, `floor_bytes`, `psi_full_avg10`, `swapin_per_s`, `low_for_s`, `late_ticks`, `record`, and the biggest process by RSS as `pid`, `comm`, `top_rss_bytes`) and `mem.guard_clear` (`reason`: `recovered` or `no_pressure`). The outbox is a ring of 64; what it drops is a gap record. The last warn not yet handed over is kept in `pending-warn.json` and reported (`reported_after_restart`) when the agent is back after a reset.

**Files**, in `memory-guard/` under the agent's identity directory (`~/.config/spark-pulse/agent/`): `mode` (`off`, `warn` or `stop`; a missing file is `warn`, an empty, unknown or linked one reads as `warn` and the answer says so), `pending-warn.json`, and `records/warn-<number>.csv` (a sequence the guard counts, never a clock) (`t_ms, avail_bytes, total_bytes, psi_full_avg10, pswpin`, one row a second). A record gets the 150 s before the warn written and synced at the warn, then the rows after it appended and synced every 5 s for 150 s, so a machine that freezes and is reset still leaves a file. The ten with the highest numbers are kept. `spark-pulse-agent uninstall` keeps the directory with the identity; `--remove-identity` removes it.

In `warn` mode the writer's look at the containers and the NVML poll run every 10 s while available memory is above 1.5 times the floor and no warning is open, and every 2 s otherwise; `off` runs neither. A `mem.guard_warn` event carries `would_stop` (the container stop would have chosen, or `none`), `would_stop_why` (`run_explains_the_shortage`, or one of the no-target reasons, `no_runtime_socket`, `runtime_did_not_answer`) and the numbers behind it. `SetMemoryGuard {mode, loading_deployments, loading_known}` (`off`, `warn` or `stop`) sets the mode and, in stop mode, tells the guard which deployments on the node have not been seen ready (believed for 30 s, then every run counts as serving): the agent writes the file only when the mode differs (a unique temp file, synced, renamed, never following a link) and answers with the guard's fact. The control plane compares the mode each node reports with `memory.guard` and sends the command when they differ, so a node that connects, and a change in Settings, are both covered. `include: ["memory_guard"]` returns `NodeStats.memory_guard` (`mode`, `state`, `reason`, `locked`, `more_warns`, `last_warn_unix_ms`, and what the guard had to drop: `dropped_samples`, `dropped_verdicts`, `dropped_events`). `stalled` is also a writer thread that is dead or has not run for 10 s ("events cannot be delivered"), and `not_running` an agent that started no guard (which is not an agent too old to have one). When the verdict ring is nearly full a clear gives way, never the warn; an agent older than the field sends none, which the page shows as "update the agent", never as off. A node that cannot be asked shows the last state with its age.

The fixtures in `agent/tests/guard/` say in their headers which readings are real (the three healthy points, held constant: MemAvailable 6.4 GB with 7.7 GB swap used; 20.9 GB with 8.9 GB swap; 24.5 GB with 8.3 GB swap, `full avg10` 0.00, about 60 swap-ins a second, IO `full avg300` 20.6 from unrelated builds) and which are synthetic. They check that the rules do not fire on those points; they are not evidence for the thresholds.

## Where it is kept

| Reading | Kept | Lost on |
|---|---|---|
| Every other GPU reading (NVML or `nvidia-smi`) | not kept: read live by `/api/memory` and `/sse/metrics` | nothing to lose |
| GPU use, temperature, power, memory and fabric traffic over time | in memory, 360 readings per node every 10 s (one hour), read by `GET /api/memory/history` (MCP `get_usage_history`) | a control-plane restart |
| Memory pressure, vmstat counters, stall series | in memory, 720 readings per node every 5 s (one hour), read by `GET /api/nodes/{id}/signals` (MCP `get_node_signals`) | a control-plane restart (the page says when its window began) |
| Host events (`gpu.xid`, `gpu.throttle`, `mem.oom_kill`, `mem.reclaim_stall`, `net.rdma_reg_mr_failed`, `mem.guard_warn`, `mem.guard_clear`, `mem.guard_stop`, `mem.guard_kill`) | the `node_events` table, 1000 rows per node and 30 days, read by `GET /api/nodes/{id}/events` (MCP `get_node_events`) | nothing; agent, helper and control-plane restarts neither lose nor repeat them, and a loss before they were read is stored as a gap |
| Events attributed to a run | that run's event timeline, 1000 per run and 30 days | the run's record being deleted |

The helper's own ring holds 1000 events and the sensor's 256. The agent polls both into its own 1000-entry ring, and the control plane polls the agent every 5 s with a cursor. [Monitoring](../guide/monitoring.md#node-events) describes the page.
