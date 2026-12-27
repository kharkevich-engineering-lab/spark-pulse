# Monitoring

Two different things are called monitoring here, and they come from different places.

## What the machines are doing

`GET /api/memory` and the `/sse/metrics` stream ask **every registered node** for its own stats through that node's agent — including the machine the control plane runs on.

```mermaid
sequenceDiagram
  participant P as Nodes page
  participant CP as Control plane
  participant N1 as Agent · spark-a
  participant N2 as Agent · spark-b
  P->>CP: GET /api/memory
  par every node, in parallel
    CP->>N1: GetNodeStats
    N1-->>CP: GPUs, memory, disks, GPU processes
  and
    CP->>N2: GetNodeStats
    N2--xCP: no answer
  end
  CP->>N1: ListManagedContainers
  N1-->>CP: which containers are ours, and for which deployment
  CP-->>P: nodes: [spark-a …, spark-b unreachable + why]
```

Two halves decide whether a GPU process is *ours*: the node says which container the process is in — it can read that, the control plane cannot — and the control plane's managed-container list says which containers it started and for which deployment. So a held GPU names the deployment holding it, and anything else is *untracked*.

**Absent measurements stay absent.** A GB10 reports `[N/A]` for GPU memory because host and device share one pool. Every measurement in the protocol is optional, and the page draws the node's unified memory, cut by run, rather than an empty GPU bar for a full machine.

**A node that could not be asked keeps its section** and says *Could not be asked*, with why. A missing section and an idle machine look identical on a page.

### The last hour

The node page's **History** section draws GPU utilization, temperature, power and memory over the last 5, 15 or 60 minutes, and each node's card on **Overview** has a line of its GPU use over the last 15. Point at a line to read a moment. The control plane reads every node every ten seconds whether or not a page is open, so what happened before you looked is there. It is held in memory only: restarting Spark Pulse empties it.

A stretch with no reading is shaded, never bridged. A node that stopped answering keeps its lines, the silence since is shaded, and the figure above the line is a dash. A figure the device doesn't report has no chart: a Mac has no temperature, and a GB10 has no GPU memory of its own. The same series is `GET /api/memory/history`.

### Fabric traffic

**Nodes** draws the cable between each pair of nodes, or from each node to a switch, with the Gbit/s each way: green when it is up and configured, dashed when it has no link or the plan is not applied. The node page's **Fabric ports** adds each port's rate and 15 minutes of what the node sent and received. The rates include RDMA, which `ip -s link` and most network monitors do not show. They need this version's agent on the node.

### Clocks, throttling and ECC

Where the NVML sensor answers (`spark-pulse-helper gpu-sensor`, run by the agent as its own user, so it needs the helper binary but not its root services), each GPU in `/api/memory` also carries its graphics, SM, video and memory clocks against their maxima (MHz), the performance state, `throttle_reasons`, ECC counters, the energy counter, the PCIe link and the driver and CUDA versions. Each node block says which reader answered in `gpu_source`: `nvml`, `nvidia-smi` (the fallback, which reads none of these) or `none`. A field the device does not support is `null`. A GB10 has no memory clock, no ECC and no meaningful PCIe link, so the node page's **GPU** section shows no row for them, and never "0 MHz".

`throttle_reasons` is `null` when it was not measured and a list (possibly empty) when it was. `throttle_faults` lists the reasons that are faults, by kind: `power_cap` (`sw_power_cap`), `thermal` (`hw_thermal_slowdown`, `sw_thermal_slowdown`), `power_brake` and `hw_slowdown`. `idle`, `sync_boost` and the clock settings are not faults. A fault shows as a chip in the GPU section and in the node's **Findings**. A power cap alone is information, because a GPU under inference load holds at its cap. Thermal, power brake and hardware slowdown are warnings. Both are read off the live stats, so they go away on the poll that no longer reports the fault.

### Limiting a GB10's GPU clock

A GB10's graphics clock can be capped, which makes it cooler and quieter for a small cost in speed. The node page has a **GPU clock limit** card for a GB10 (no other GPU is offered it). It is off until you click: **Limit to 2,200 MHz (recommended)**, **Other value** (1,400 MHz up to the GPU's own maximum, 3,003 on a GB10), or **Remove limit**. It is the node's helper that does it (`SetGpuClockLimit`: `nvidia-smi -lgc 1400,<limit>`), and it keeps the limit across a reboot with one small unit, `spark-pulse-gpu-clock.service`. Removing the limit disables and deletes that unit and runs `nvidia-smi -rgc`.

- **What the card says is the limit this app set.** The driver reports no locked clock (`nvidia-smi -q -d CLOCK` has no such line, and `--query-supported-clocks=gr` answers `[N/A]` on a GB10), so a limit set by hand is not seen, and removing the limit resets the clock to the driver's default, a hand-set one included.
- **Whether it holds is read from the clock under load.** With a limit set and the GPU at 30% or more, a graphics clock more than 50 MHz above the limit reads *Not in effect*. With no load it says to check under the next load.
- **Two nodes, one limit.** A run over two nodes is only as fast as the slower one. The card is per node, so set the same value on both.
- **A node whose helper is missing or too old** says so on the card; nothing is changed from outside the helper.
- **Power limits do not exist on a GB10**, which is why the clock is what there is to limit.

`nvidia-smi -lgc` is not in NVIDIA's DGX Spark pages. The figures people quote for it, about 12 C cooler, 36% less power and 1% slower decode with two-node vLLM, and fewer hard power-offs under load, are another user's measurements, not ours. Measure your own run before and after.

The idea comes from [local-ai-system-optimiser](https://github.com/0xWhiteMage/local-ai-system-optimiser) (MIT licence); no code is taken from it.

### The shape of free memory

`MemAvailable` says how much memory is free, but not what shape it's in. On unified memory the GPU maps weights with large pages, and a large page needs a physically contiguous block under it. The agent reads `/proc/buddyinfo` (free blocks per order, summed over zones) along with the page size. `tools/memory_shape.py` turns that into **Contiguous free** on the node page: how much of the free memory is in blocks of 2 MiB or more, and the largest block. A card with memory of its own shows nothing, because the host's pool is not where its weights go.

The buddy allocator's free memory excludes the page cache, so it is usually far below `MemAvailable`. The pre-flight's **Memory shape** line reports that gap as cache the kernel can drop. It warns, and never blocks, when less than half of at least 1 GiB of free memory is in blocks of 2 MiB or more. The remedy it gives runs only with no engine on the node: `sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory'`. The 50% threshold is a first guess, to be moved by measurement.

For reference, a DGX Spark runs 4 KiB pages with 14 orders, so its largest possible block is 32 MiB. On 2026-11-23, 21 days up with a run loaded, one had 1.5 GiB free, 52% of it in 2 MiB+ blocks, and 22 GiB of cache.

### Compacting memory before a run

Settings → **Runs** has the compaction switch, and lazy NCCL communicators sit under **Advanced**, both saved with the rest of the form. Both are off by default.

**Compact before launch** (`memory.compact_before_launch`). After the images and the model are ready and before the first rank starts, the control plane asks each node of the run, in parallel, to run what the remedy above runs: `sync`, then `3` into `/proc/sys/vm/drop_caches`, then `1` into `/proc/sys/vm/compact_memory`. It is the agent's `CompactMemory` operation. When the node runs the privileged helper, its `actions` unit does the two writes; on a node without one, the agent is rootless, so each write goes through `sudo -n /usr/bin/tee <path>` with the value on stdin. Each event says which path wrote (`via the helper` or `via the sudo rule`), and with neither the event points you at the node's doctor, where the helper is installed. The agent installer's sudoers drop-in, `/etc/sudoers.d/spark-pulse-agent-memory`, grants exactly those two argument vectors, with no wildcard:

```
<user> ALL=(root) NOPASSWD: /usr/bin/tee /proc/sys/vm/drop_caches, /usr/bin/tee /proc/sys/vm/compact_memory
```

Because the rule names the whole command line, it cannot be used to write any other file. It is installed under the same opt-in as the network rule (the browser onboarding sets it); a node enrolled before this existed needs its agent reinstalled once.

- **A node another run is on is skipped.** Dropping caches and compacting stall everything on the node, so a serving engine is left alone. The test is the one the port choice and memory budget use (`placement._occupied_nodes`), less the run being started.
- **It never fails the deploy.** A missing helper and sudoers rule, an agent too old for the operation, a timeout (60 s per write) or a node that cannot be asked each leave an event saying so, and the run goes on.
- Each node leaves one event on the run, for example `spark-b: 25.1 GiB → 80.3 GiB free in blocks of 2 MiB or more`. The deploy preview says memory will be compacted when the switch is on.

**Lazy NCCL communicators** (`memory.lazy_nccl_communicators`, experimental). Sets `TORCH_DIST_USE_NCCL2=0` on every rank of a multi-node run, for any engine, so that torch builds NCCL communicators when first used rather than all at once. It applies to torch 2.16 and later; the claim that it returns memory on a head rank comes from one operator's three-node run and is not yet measured on our images. A recipe that sets the variable itself wins. It is part of how a run is deployed, not of what it is, so it does not change the run's `intent_hash`.

### Memory the operating system holds

DGX OS ships a full desktop, and on unified memory every MiB a background service holds is a MiB the model cannot have. Settings → **Nodes** has a **Node clean-up** group with one switch per item, nine in all. **Enable all** there turns on these and nothing else.

Switching one on means *check this*. It adds a finding to each node's doctor, and nothing is applied to any node from Settings. Applying is a click on one node's doctor, per node and per item, and each has a **Restore**. The doctor shows `3 of 7 applied` and what each unit holds now (`systemctl show -p MemoryCurrent`). A unit the node does not have is *not present*, not a finding. The default is none selected, so a fresh install's doctor reports nothing new.

| Item | Units | What it frees | What you lose | Undo |
|---|---|---|---|---|
| `desktop` | default target `multi-user.target`, `gdm3.service` | the GNOME session, about 1 GiB with a user logged in | an attached monitor shows a text console; SSH and the control plane are not affected | `set-default graphical.target`, `enable --now gdm3.service` |
| `bluetooth` | `bluetooth.service` | the Bluetooth daemon | Bluetooth keyboards and audio | `enable --now bluetooth.service` |
| `printing` | `cups.socket`, `cups.path`, `cups-browsed.service`, `cups.service` | the print server and its printer discovery | printing from the node | `enable --now` each unit |
| `snapd` | `snapd.socket`, `snapd.seeded.service`, `snapd.snap-repair.timer`, `snapd.service` | the snap daemon and its refresh timers | installed snaps stop updating, and any service a snap runs stops | `enable --now` each unit |
| `dgx_dashboard` | `dgx-dashboard.service`, `dgx-dashboard-admin.service` | the dashboard, whose update check peaks near 850 MiB and wakes fwupd and PackageKit | the dashboard page | `enable --now` each unit |
| `fwupd_refresh` | `fwupd-refresh.timer`, and a `stop` of `fwupd.service` | the daily firmware metadata refresh | automatic firmware update checks; run `fwupdmgr` by hand | `enable --now fwupd-refresh.timer` |
| `watermark_boost` | `vm.watermark_boost_factor` | up to 0.87 GiB of `MemAvailable` the kernel holds back after fragmentation | nothing measurable on a node that serves models | remove the file, set 15000 |
| `swappiness` | `vm.swappiness`, set to 10 | engine memory the kernel would swap out while it still holds file cache | file cache goes first, so a model may be read from disk again | remove the file, set 60 |
| `splash` | `splash` on the kernel command line (`/proc/cmdline`) | the boot splash | the graphical boot screen | add `splash` back, `update-grub`, reboot |

Notes on the items that need care:

- **The desktop and snapd ask first.** The node page puts a confirmation in front of both. The desktop's names the text console; snapd's lists every snap that would stop updating, read from `snap list`. Check that list first. On the node this was written from every snap was a desktop application, and Docker, the NVIDIA driver and Tailscale came from apt, so none of them were affected.
- **fwupd stays installed.** It delivers EC, UEFI, ConnectX-7 and NVMe firmware. Only the refresh timer is disabled. The running `fwupd.service` is stopped with `systemctl stop fwupd.service`, a stop with no disable, and `fwupdmgr` starts it again on demand, so undoing the item has nothing to put back for it.
- **The watermark boost** is written to `/etc/sysctl.d/90-watermark-boost.conf` and applied with `sysctl -w`. Restore removes the file and sets the kernel's default, 15000. The node's earlier value is not recorded, so a node that had a custom one gets the default back.
- **Swappiness** works the same way through `/etc/sysctl.d/90-swappiness.conf`, and goes back to the kernel's default, 60. A value of 10 or less counts as applied, whoever set it. The doctor offers it on a node that is swapping even when it is not selected here, because it is the setting for that. It stops the kernel choosing an idle engine over file cache; it does not make memory, so a node that keeps swapping needs a smaller run.
- **What is left alone.** `avahi-daemon`, `ModemManager`, `wpa_supplicant`, `udisks2`, `upower` and `multipathd` hold 2 to 25 MiB each. Several are how a node is found or reached (mDNS, Wi-Fi), and the saving is not worth a node that cannot be reached afterwards.
- **`splash` is advice only.** The doctor reads `/proc/cmdline` and, when `splash` is there, says so, with no Apply and no Restore, because the fix is a GRUB edit and a reboot. The finding gives the steps: edit `GRUB_CMDLINE_LINUX_DEFAULT` in `/etc/default/grub` to drop `splash`, run `sudo update-grub`, reboot. To go back, add `splash` to that line, run `sudo update-grub` and reboot. It has no sudoers line.
- **Display memory is a tip.** On a GB10 with no desktop running, the clean-up table adds a *Display memory* row that says where the setting is: in the UEFI menu, **Advanced > Advanced Menu > Platform Configuration > Display Reserved Memory** (Auto, 0.5, 1, 2 (the default) or 4 GB). NVIDIA recommends 0.5 GB for a headless system; Auto came with the October 2026 firmware, a restart is needed, a value too small can break a connected display, and a partner's system may get the firmware later ([UEFI settings](https://docs.nvidia.com/dgx/dgx-spark-uefi/advanced-tab.html)). NVIDIA documents no command and no EFI variable for it, so nothing here writes firmware, and the doctor does not say how much is reserved now: that cannot be read without root.
- **No packages are removed.** Disabling `gdm3` and the graphical target is the reversible equivalent of uninstalling GNOME: nothing is deleted, and Restore brings the desktop back.

How it is applied follows how the doctor repairs anything ([how a repair picks its way in](doctor.md#repairs-and-how-one-picks-its-way-in)). Where the node's helper offers `SetTuning` (and `SetConsequentialTuning` for the desktop and snapd, the second only while sign-in is on), the helper does it and nothing below is needed. Otherwise, on a peer, over SSH with the control plane's key: each command runs through `sudo` with the password typed into the doctor, or none if the agent's sudoers drop-in is installed. On the control node, which the doctor reads over its own agent and never changes over SSH, each finding carries the exact `sudo` lines to run there, for both directions. The agent installer's third drop-in, `/etc/sudoers.d/spark-pulse-agent-tuning`, installed under the same opt-in as the other two, grants one literal command per line and no wildcard:

```
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl disable --now bluetooth.service
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl enable --now bluetooth.service
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl set-default multi-user.target
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl set-default graphical.target
<user> ALL=(root) NOPASSWD: /usr/sbin/sysctl -w vm.watermark_boost_factor=0
<user> ALL=(root) NOPASSWD: /usr/sbin/sysctl -w vm.watermark_boost_factor=15000
<user> ALL=(root) NOPASSWD: /usr/bin/rm -f /etc/sysctl.d/90-watermark-boost.conf
<user> ALL=(root) NOPASSWD: /usr/sbin/sysctl -w vm.swappiness=10
<user> ALL=(root) NOPASSWD: /usr/bin/rm -f /etc/sysctl.d/90-swappiness.conf
<user> ALL=(root) NOPASSWD: /usr/sbin/sysctl -w vm.swappiness=60
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl stop fwupd.service
```

The file has the same pair of lines for every unit named above. It has no `tee` of the two `/etc/sysctl.d` drop-ins, because sudoers cannot pin what `tee` writes: persisting a sysctl tuning goes through the helper, or asks for the sudo password over SSH (the live `sysctl -w` and the `rm -f` restore stay passwordless). A unit name is not data, so each is pinned, and the rule cannot disable a unit the catalogue does not name. Settings keeps the choice in `memory.node_tuning`, a list of ids that must come from the catalogue in `spark_pulse/agent/node_tuning.py`.

### Pressure

The node page's **Pressure** section charts the last hour of memory pressure: the kernel's PSI stall shares (`some` and `full`, ten-second averages) and reclaim stalls per minute, from `/proc/pressure/memory` and `/proc/vmstat`, read every five seconds. Where the helper's `serve` unit runs, it adds the time spent in direct reclaim and in compaction. The window is held in the control plane's memory only, and a restart empties it. A kernel without PSI says so rather than drawing zero. It is `GET /api/nodes/{id}/signals` and the `get_node_signals` tool.

### Node events

The node page's **Events** list is what the host itself reported: GPU Xid errors, OOM kills, reclaim stalls, RDMA registration failures, with the process and, where there is one, the container and the run it belongs to. Counters tell you something happened; this says what, when and to which process, and it is kept, so a kill at 03:00 is still there at 09:00.

The control plane reads each node's agent every five seconds with a cursor and stores every event once, at most 1000 per node and 30 days. A restart of the agent, the helper or the control plane neither loses events nor repeats them. When events were lost before they were read (the helper restarted, a ring filled, or the agent restarted) the list says *events were missed here* and why, instead of hiding it; the loss is itself a stored event, so it is never forgotten. A node that cannot be asked says **Not reachable**, which is not the same as having nothing to report. The same list is `GET /api/nodes/{id}/events` and the `get_node_events` tool.

GPU Xid errors come from the NVML sensor, which watches for them as the agent's own user: `gpu.xid`, source `sensor`, with the code in `detail.xid`. It also records a performance-state or clock change that comes with a throttle reason that is a fault (power cap, hardware or thermal slowdown, power brake) as `gpu.throttle`; `idle` is not a fault and is never recorded, nor is a power cap alone while the GPU is idle (P8 or above). Faults that clear and return within 60 s are one event. When the sensor is not watching (no helper binary beside the agent, NVML did not start, the driver refused the Xid registration, a wait that hung), the Events list says **GPU errors are not being watched on this node** with the agent's reason, and the answer's `sources` entry for `sensor` says `available: false`. Before the sensor has answered, and while it is still registering, the entry is `available: null` and the list says it is not known yet. A quiet list therefore never reads as a healthy GPU.

The list shows 25 events at a time, with **Newer** and **Older** under it. **Search events** looks through every stored event, not only the page shown, for all the words typed: the kind, process, PID, container, run, detail (`reasons=sw_power_cap`) or UTC date (`2026-12-11`).

### Health sweep

Failures that matter develop between visits: a clock that drifted, a link that fell to a lower rate, a node that started swapping. Every **Health sweep** interval (Settings, Features; 600 seconds by default, 0 turns it off, otherwise 60 to 86400) the control plane asks each node, through its own agent, for the doctor's light checks, one read per node, and keeps the answer. It never logs in and never repairs: a finding sends you to that node's doctor.

The node page's **Findings** lists what the sweep found, and the Nodes list marks a node with a warning dot (a broken check is a warning on the node, never "dead"). A node that could not be asked at the last sweep keeps its previous findings and says **Could not ask this node**, with the reason; it is never shown as healthy. Checks that compare with the last reading (swap activity, fabric error counters) report from the second sweep on. A node a run is starting on is left alone until it is up. The result is `GET /api/nodes/{id}/health` and the `get_node_health` tool.

The node page's **Doctor history** keeps what the doctor found and did: a read that found something (or whose results changed), each treat, and every repair step with how it ran (helper, SSH or a line left for you) and whether it applied, with who ran it when sign-in is on. The newest 500 rows per node are kept, for 90 days; removing a node removes them. It is `GET /api/nodes/{id}/doctor/history` and the `get_node_doctor_history` tool.

### Ending a process

`DELETE /api/memory/processes/{pid}?node=…` works on any node:

- If the process is inside a container this control plane started, the **container** is stopped. Killing the process inside would leave the container holding its ports, and whatever supervises it would start the process again.
- Otherwise the process is signalled through that node's agent.

The same pid on two Sparks is two different processes, which is why the node is part of the address.

### Internet access

A node's page has an **Internet** line: whether its agent can reach the Hugging Face Hub and the image registry the control plane pulls engines from. A check is one `HEAD` of a small public file on the Hub endpoint and one `GET /v2/` per registry host, with a short timeout and no credential; any HTTP answer, a 401 included, counts as reachable. *Check now* runs it at once (`POST /api/nodes/{id}/outbound-probe`).

A node makes no such request on its own. The checks run in the background only while a setting reads the answer: `models.download_on` set to anything but `control`, or `image_registry.host: off`. While one does, the checks repeat every ten minutes while the agent stays connected, and start or stop when the setting (or the model source's endpoint) is saved, with no reconnect; the save itself never waits on the nodes. *Not checked yet* means unknown, which is never read as down. A reading from *Check now* is dropped by the agent after 15 minutes, and any reading older than twenty minutes is shown as unknown.

The agent honours `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` from its own environment (a tunnel through `CONNECT` for https, an absolute-URL request for http). `NO_PROXY` takes names, `host:port`, addresses, CIDR ranges and `*`. Loopback is never proxied, and nothing else from the environment decides. When a proxy carried a request the line says so. A registry named with a scheme (`http://mirror:5000`) is asked over that scheme; a bare host over https. Every distinct Hugging Face source endpoint is checked and listed on its own line. A host whose certificate the node does not trust still counts as reachable, and the line says *certificate not trusted*: it answered, and a private CA is an operator's call.

## What an engine is doing

Separately, a sampler scrapes each running deployment's own `/metrics` — Prometheus text — every five seconds into a ring of 720 readings: one hour, in memory, lost on restart. `GET /api/deployments/{id}/metrics` returns that window with an `available` / `reason` / `detail` triple, so a deployment publishing nothing (SGLang without `--enable-metrics`, an unreachable endpoint, a body nothing recognises) says which of those it is instead of showing an empty chart.

A run's page draws the window as small charts, or says *Idle* when nothing was asked of the engine in it.

Token throughput is differenced from counters. A counter that goes backwards is an engine restart, so that interval's rate is `null` — never a negative spike.

There are no percentiles: both engines publish histograms only, and inventing a p99 from a histogram bucket would be making one up.

There is deliberately no persistence. Retention is Prometheus's job; this window exists so you can see the last hour without deploying one.
