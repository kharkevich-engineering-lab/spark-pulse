---
title: Monitoring
description: What the Nodes pages and a run's page show about memory, the GPU, the fabric and the engine, and how to read a gap in them.
---

Two things are called monitoring here. One is what the machines are doing, read from each node's agent. The other is what an engine is doing, read from the engine's own metrics.

## Whether Spark Pulse itself is working

`/health` answers `ok` as long as the process is up, which is all a load balancer needs. For more, **GET** `/api/health` (the MCP tool `get_control_plane_health`) says whether the database answers, when each background task last passed and its last error, whether the control node's own agent is running and how often it was restarted, and how the scheduler (the reconciler) is doing. A task that has made no progress for three of its periods plus its longest step counts as stopped; the database is asked with a three-second limit, and while one question is still unanswered the last answer is returned with its age. `status` is `ok` or `degraded`, and `problems` lists what makes it degraded; the Overview shows the first of them as one line and nothing when all is well. See [Troubleshooting](troubleshooting.md#spark-pulse-itself-is-not-working) for what each means.

## What the machines are doing

The control plane asks every registered node, the machine it runs on included, for its stats through that node's agent. **Nodes** is the table, and a node's name opens its page. [A tour of the UI](tour.md#a-nodes-page) lists what is on a node's page. This page says how to read it.

**A reading that is absent stays absent.** A GB10 reports `[N/A]` for GPU memory because the CPU and GPU share one pool. So the page draws the node's memory, cut by run, and not an empty GPU bar. A figure the device does not report has no chart: a Mac has no temperature, and a GB10 has no memory clock, ECC or meaningful PCIe link, so those rows are missing, never "0".

**A node that could not be asked keeps its last reading** and says *Could not be asked*, with why. A missing reading and an idle machine look the same on a page, and only one of them is fine. A stretch with no reading is shaded in a chart, never bridged.

**A GPU process is named after the run that holds it.** The node says which container a process is in. The control plane knows which containers it started. Anything else is *untracked*.

### History

**History** on a node's page draws GPU utilization, temperature, power, memory, CPU use and the hottest sensor over the last 15 minutes, 1, 6 or 24 hours, 7 or 30 days. Point at a line to read a moment. Each node's card on **Overview** has a line of GPU use over the last 15 minutes. The control plane reads every node every ten seconds whether or not a page is open.

- **The last hour** is drawn from every reading.
- **A longer window** is drawn from points: one a minute for 6 hours, one every 5 minutes for 24 hours, every half hour for 7 days and every 2 hours for 30 days. The line is the average of each point and the shade around it runs from the lowest to the highest reading, so a short peak still shows. The figure above it is the average of the window.
- **A shaded gap** is time with no reading: the node was silent, or Spark Pulse was not running.
- **It is kept for 30 days**, in Spark Pulse's database, and survives a restart. After a restart the last hour is drawn from points of a minute until a new hour has been read. Removing a node deletes its history.

There is nothing to turn on, and no history from before this version. **Pressure** and a run's engine metrics have the same choice of window. For queries, alerts or more than 30 days, scrape the engines' metrics with Prometheus.

### Fabric traffic

**Nodes** draws the cable between each pair of nodes, or from each node to a switch, with the Gbit/s each way: green when it is up and configured, dashed when it has no link or the plan was not applied. A node's **Fabric ports**, under **Hardware**, adds each port's rate and 15 minutes of what the node sent and received. The rates include RDMA, which `ip -s link` and most network monitors do not show. They need this release's agent on the node.

### Clocks, throttling and ECC

Where the NVML sensor answers, the **GPU** section shows each GPU's clocks against their maximums, the performance state, ECC counters, energy, the PCIe link and the driver and CUDA versions. The sensor is part of the helper binary, but it runs as the agent's own user, so it does not need the helper's root services.

A throttle fault shows as a chip in that section and as a line in **Findings**. Thermal slowdown, power brake and hardware slowdown are warnings. A power cap alone is information, because a GPU under inference load sits at its cap. Idle and clock-setting reasons are not faults. A fault goes away on the next reading that no longer reports it.

### Limiting a GB10's GPU clock

A GB10's graphics clock can be held at or below a limit you choose. The node's **Hardware** tab has a **GPU clock limit** card for a GB10 (no other GPU is offered it, and the helper and the API both refuse one elsewhere; taking a limit away is allowed anywhere). It is off until you click: **Limit to 2,200 MHz (suggested)**, **Other value** (1,400 MHz up to the GPU's own maximum, 3,003 on a GB10), or **Remove limit**. It is the node's helper that does it (`SetGpuClockLimit`: `nvidia-smi -lgc 1400,<limit>`), and it keeps the limit across a reboot with one small unit, `spark-pulse-gpu-clock.service`. The unit is retried up to five times if the driver is not ready at boot, gives up on each try after 30 seconds, and nothing waits for it. **Remove limit** disables and deletes that unit and runs `nvidia-smi -rgc`; with no limit of ours, **Reset the clocks** runs the same reset, which clears any limit, one set by hand included.

- **Applied since the last start.** *Kept across restarts* and *applied* are read from the unit's own state (`systemctl is-enabled` and `is-active`). A limit whose unit failed at boot reads *Set to N MHz, but not applied since the last start*, with **Apply again**.
- **What the card says is the limit this app set.** The driver reports no locked clock (`--query-supported-clocks=gr` answers `[N/A]` on a GB10), so a limit set by hand is not seen, and removing the limit resets the clock to the driver's default, a hand-set one included.
- **Whether it holds is read from the clock under load.** With a limit set and the GPU at 30% or more, a graphics clock more than 50 MHz above the limit reads *Not in effect*. With no load it says to check under the next load.
- **Two nodes, one limit.** A run over two nodes is only as fast as the slower one. The card is per node, so set the same value on both.
- **Removing the helper leaves the limit.** Nothing uninstalls the helper's units today, so take the limit off first (**Remove limit**), or by hand: `sudo systemctl disable --now spark-pulse-gpu-clock.service`, `sudo rm /etc/systemd/system/spark-pulse-gpu-clock.service`, `sudo nvidia-smi -rgc`.
- **The helper's unit must be able to write `/etc/systemd/system`.** It is declared with the action, so a helper installed with this release can; a unit installed long ago may not, and the card then says to reinstall the helper.
- **A node whose helper is missing or too old** says so on the card; nothing is changed from outside the helper.

`nvidia-smi -lgc` is not in NVIDIA's DGX Spark pages. The figures people quote for it, about 12 C cooler, 36% less power and 1% slower decode with two-node vLLM, are another user's measurements, not ours: it reads as less heat and power for about 1% speed until you measure your own run before and after.

The idea comes from [local-ai-system-optimiser](https://github.com/0xWhiteMage/local-ai-system-optimiser) (MIT licence); no code is taken from it.

### Measuring a setting before and after

Under the clock-limit card, **Measure 2,200 MHz against now** benchmarks a chat run that is **already serving** nine times: a warm-up that is thrown away, then A B B A B A A B (A is the nodes as they were, B the limit tried). It says in one sentence whether decode speed was faster, slower or made **no measurable difference**, with temperature and power beside it. It starts no run: with none serving it offers nothing.

![The clock limit card after a finished measurement](../assets/screenshots/clock-trial.png)

*A finished measurement on the clock-limit card. The figures are simulated: this is the simulation backend, not a real GB10.*

- **Every node of the run.** A run over two Sparks is only as fast as the slower one, so the limit is set, sampled and put back on every node of the run, all or nothing. If one node cannot be limited (no helper, not a GB10, not answering) it refuses before anything changes, naming the node. The sentence and the record name the nodes; power is the sum over them and temperature the hottest.
- **The button says what it costs.** The minutes come from that run's own measured speed (20 when it was never measured; 30 or so for a slow run, and it says so on the button), and the run's real users will notice: the benchmark's requests share its engine, and the clock changes underneath it.
- **How it decides.** Each leg is one reading: the mean decode speed of its three requests (three requests of one leg are not three independent samples, so the leg is the unit). The order A B B A B A A B puts both conditions at the same mean time, so a steady drift over the trial cancels, and a line for the drift is fitted anyway; the noise is judged from what the eight legs leave over (five degrees of freedom). Decode speed alone decides faster, slower or no measurable difference, and gives the range the change is in. Temperature and power sit beside it, each at a smaller share of the 5%, so that the three together wrongly call a difference less than one time in twenty (about 4%). A reading a node did not give is left out, not shown as 0.
- **What it can find.** With a noise between legs of 1% it finds a **3.3%** change in decode speed eight times in ten, and with 2% a **6.5%** change; a smaller change is "no measurable difference", and the answer says what size it could have seen. **"No measurable difference" does not mean zero.** A cost of about 1% in speed is below what the trial can see: it means smaller than the size printed beside it. That size comes from an upper bound of the noise seen (four in five trials), with a floor, because a lucky quiet trial would otherwise promise what it cannot find; it is found at least three times in four (`tests/test_setting_trials_statistics.py`). It is checked by simulation in `tests/test_setting_trials_statistics.py`: under 5% false calls at 1% and 2% noise, with a steady drift, with a warm-up still settling, with readings that go together within a leg and with neighbouring legs that follow each other.
- **Temperature is indicative.** A GPU takes minutes to reach its temperature after a clock change and a leg settles for a minute, so the answer calls temperature indicative. Power follows the clock at once and is not.
- **Other traffic.** The benchmark sends one request at a time, so the engine's own gauges (running above one, anything waiting) say when somebody else uses it. Such a leg is voided and run once more; a second one ends the measurement with "Too much other traffic to tell". A setting never stays on because a measurement failed: every node is put back as it was, like a cancel, and **Apply anyway** is offered instead of Keep and Undo (so is it when a figure is missing). Applied that way it can be kept or undone like any other. Keep and Undo are offered whatever the verdict of the three real ones (faster, slower, no measurable difference). The gauges are sampled every few seconds, so a short request between two samples slips by, and an engine that publishes no gauges is marked "could not be checked", never quiet.
- **The setting goes back, if it is still ours.** The value each node had, and the one the measurement set there, are written before anything changes, and the debt is worked out in the same transaction that ends the trial. **Cancel** ends the leg in flight (from any replica) and puts it back at once; a failed leg puts it back; and if the control plane restarts midway, the next one does within a minute and the record reads *interrupted*. Each node is read first and put back only where it still holds what the measurement set: a node somebody changed since is left as it is, and the answer says so. A node that cannot be reached stays owed, the page says why, and the leader loop tries again. It does not hold the node for ever: a node that is no longer registered is dropped from the debt at once with a note, one that stays away is given up after **24 hours** with a note naming what it may still hold and how to clear it (set the limit again from its page, or `sudo nvidia-smi -rgc` on it), and **Stop trying** drops it whenever a person says so. Each of those frees the node and the run for the next measurement.
- **A value cannot be told from the measurement's own.** Setting a limit through Spark Pulse (the page, the API or MCP) while a restore is owed cancels the debt for that node, so a measurement never undoes a person's choice. By hand with `nvidia-smi` Spark Pulse cannot see it, so a limit set by hand to the very value the measurement set is put back within the 24 hours.
- **Nobody else changes the node meanwhile.** While a measurement runs on a node, or on any node of its run, the limit cannot be changed there through Spark Pulse: the request is refused with 409 ("a measurement is running on this node: cancel it first") and the card says so instead of showing the form. A node changed on the node itself during a measurement (its value is neither what it held nor what the measurement set) ends it with that as the reason, and that node is left alone.
- **One at a time.** A node, and a run, take part in one measurement at a time, enforced by a unique key written with the record.
- **When it finishes** the setting stays at the tried value, and you choose **Keep** (stored on the server, so it is not offered again) or **Undo** (the same read-first rule). The legs are ordinary benchmarks, so **Compare the legs** opens the eight counted ones on the compare page. Old records are pruned (the newest 100, and nothing older than 60 days).
- **API and MCP.** `GET /api/trials/runs?node_id=`, `GET /api/trials`, `GET /api/trials/{id}`, `POST /api/trials`, and `POST /api/trials/{id}/cancel`, `/keep` and `/undo` (MCP: `list_trial_runs`, `list_setting_trials`, `get_setting_trial`, `start_setting_trial`, `cancel_setting_trial`, `keep_setting_trial`, `undo_setting_trial`). Only a chat run and the GPU clock limit are measured today.

### The shape of free memory

Free memory has a shape as well as a size. On unified memory, the GPU maps weights with large pages, and a large page needs a physically contiguous block. **Contiguous free** on a node's page is how much of the free memory is in blocks of 2 MiB or more. Its (i) has the amounts and the largest block. A card with memory of its own shows nothing there.

The pre-flight's **Memory shape** line warns, and never blocks, when less than half of at least 1 GiB of free memory is in such blocks. It also reads the kernel's zone `Normal` on its own, where the GPU driver's allocations come from, so large blocks in another zone cannot hide it: when practically none of at least 1 GiB free there is in blocks of 1 MiB or more, it says the engine may not start at all (the driver fails with `CUDA_ERROR_OUT_OF_MEMORY` while building its context, though memory is free). That threshold is not measured beyond two failures, so it warns and does not block. The kernel's page cache is not counted as free here, so the figure is usually far below what `free` reports. Dropping the cache and compacting memory moves it.

**Tidy memory**, beside Contiguous free on the node's page and beside the pre-flight's Memory shape warning in the deploy form, does that now. It answers what was done, through which path (the helper, else the sudo rule the agent installer adds), and the unbroken memory before and after, in seconds. The pre-flight then runs again. One tidy runs per node at a time, it has a 35 second limit, and it leaves an event on the node. When the node did not answer in time, or the helper took the request and did not answer, the result says **Not confirmed**, which is not the same as failed: the write may have happened. The node then stays locked for two minutes, and a new request says so. The figures are zone Normal, where the GPU driver allocates and where the warning is judged. A Mac has no page cache to drop, so it is not offered there. Only when the node has neither the helper nor the sudo rule does the page show the command to type on the node instead:

```bash
sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory'
```

![Tidy memory beside Contiguous free, after one press: the path and the unbroken memory before and after (simulated node)](../assets/screenshots/tidy-memory.png)

*One press on Tidy memory. The figures are simulated: this is the simulation backend, not a real GB10.*

With a run on the node, Tidy memory asks first. Dropping cached files means builds and model loads on the node read from disk again for a while, and the running model may pause briefly. How a serving model takes it under load is not measured. A tidy does not last: a build on the node used up the gain within a minute, so tidy directly before a start, not ahead of it.

**Settings → Runs → Tidy memory before a start** tidies each node of a run before the first rank starts, on nodes with no other run, and never fails a deploy: a node it cannot reach leaves an event and the run goes on. It is off by default.

**Tidy a busy node whose memory has no unbroken block** is off by default, because the effect of a tidy on an engine serving under load is not measured: the running model may pause. When it is on, a node another run is on is skipped by the setting above, except when its memory, read at that moment, has practically no block of 1 MiB or more (the case where the engine may not start at all). Then it is tidied once, directly before the first rank starts, and the event says why. A node that is merely fragmented, with a run on it, is never tidied, and an occupied node is tidied automatically at most once in 30 minutes, and not again for a restart of the same run. A start never waits more than about 40 seconds for any of this: a node still at it leaves an event and the run goes on. Nothing tidies on a schedule or in the background; restarting the control plane forgets the 30 minutes.

### Pressure

**Pressure** charts memory pressure over the window you pick, up to 30 days (see [History](#history)): how much time tasks stalled waiting for memory (`some` and `full`, ten-second averages) and reclaim stalls a minute. Where the helper runs, it adds the time spent in direct reclaim and compaction. A kernel without pressure information says so and draws nothing.

### Memory guard

On a Spark the CPU and the GPU share one pool of memory. A run that outgrows it does not fail: the node freezes, and only a power cycle brings it back. Each node's agent therefore watches its own memory and says so while it can still be heard.

It warns when the available memory has been short (2.5% of the node, at least 3 GiB, never more than 10% of it) for 15 seconds **and** the kernel is stalling on memory or reading pages back from swap at a high rate. Swap that is merely large, or a low *free* figure that the page cache explains, does not warn. It says so again when memory has recovered, or when nothing has pressed for five minutes though memory is still low. A kernel without pressure information is not watched at all, and the node page says why. A Mac is not watched.

The warning is a node event (**Memory running out**) with the numbers and the biggest process by memory, and it shows on the node's card on the Overview while it is open. Every warning leaves its series. One is an event per 30 minutes per node, unless a later one is clearly worse; the others are counted, and the node page says "N more since" with the time of the last. Around each warning the agent keeps the series in `memory-guard/records` beside its identity, written at the warning and appended every few seconds, so a node that freezes and is reset still leaves a file. The node page says whether the guard is watching, and for a node that cannot be asked, what it last said and how long ago.

**Settings → Nodes → Memory guard** is `Warn`, `Stop the run` or `Off`. Each node keeps the mode, so it holds when the control plane is gone. `Warn` is the default and stops nothing.

**Stop is new and opt-in.** With it, if a warning is still open ten seconds after it was raised (or sooner for a run that is still loading and whose free memory is still falling so fast it would end within about three seconds), the guard may stop one of this product's runs on that node so the node does not freeze. **When in doubt it stops nothing, and the node page says why.** It stops a container only when all of these hold:

- the container carries our labels **and** this install's own label (written when the container is created). A run started before you chose Stop has no such label, is never stopped, and the node page says how many runs need a **redeploy** to be covered;
- the run's own growth over the last 30 s (anonymous, shared and kernel memory plus what the group has in swap, less the pages that are in both, or the GPU memory NVML reports for its processes, whichever is larger; page cache is not growth, and memory paged back in from swap is not growth) is at least 512 MiB and explains at least half of the fall in available memory over that window;
- everything else that grew on the node grew less than that run. That is the sum, over every process that is not this run's, of its growth where it grew (resident memory plus the GPU memory NVML reports for it); one that ends does not hide another that grows, and a process that is new in the window counts in full. Runs of this product that carry no install label, and other installs' containers, count as not this run's. A process whose GPU memory NVML will not size means what else grew cannot be said, and the guard stops nothing. The same goes when NVML has answered on this node before and is silent now, and when the last 30 s mix readings with and without GPU figures: what else grew is compared like with like, or it is unknown.

If memory fell and it cannot be attributed to a run (for instance because NVML did not answer lately), there is no target and the guard names what it saw (`growth_unexplained`, or `top_not_ours` with the biggest foreign grower). It never picks a run by age or size alone. A load that stopped growing more than 30 s ago is not attributed: the guard looks at the last half minute only. NVML on a GB10 is the only reading that sees a load (CUDA memory is in neither the group nor the resident size); if NVML has not answered for 10 s the guard cannot tell who uses the GPU memory, stops nothing, and the node page says "cannot tell who uses the GPU memory". That failure is safe. A run counts as loading only when the control plane says it has not been seen ready; if the node has not been told lately, every run is treated as serving and the fast path is off. The fast path also needs the newest samples still falling and some memory stall, so a load that has levelled off under the floor is not stopped.

The guard asks the one container it chose, and only that one: the engine's processes get SIGTERM (a container's own process 1 ignores it). It waits 20 s if the run was serving and 5 s if it was loading. If the shortage ends in that time (the engine's processes have exited, which is judged from the container's control group because its process 1 stays up; the container is gone; or memory is back above the clear level), nothing more is done; a new warning starts over. Otherwise that same container, never another that was armed since, is killed (SIGKILL) earlier if less than 0.5 GiB is left or the node is stalled on memory more than half the time. The kill goes to the container's processes first and to the container runtime second, so a starved runtime does not hold it back, and the event says what was seen afterwards: `exited`, or `not_exited` ten seconds later. The run goes to **error** with the numbers and what to change (a lower `gpu_memory_utilization`, or stop what else runs on that node), every rank of it comes down, and **nothing restarts it**: a run the guard stopped stays stopped until you start it again. A late or repeated event for a run that has been replaced since changes nothing. After a kill that was seen to work, the GPU is given time to settle.

What it can and cannot do: it helps against memory that runs out over **seconds**. It does not help against memory taken **all at once**: the kernel's own OOM killer acts first and the guard has no time to warn. The check before a run starts (the pre-flight, and the memory gate at launch) is what prevents that second case; the guard is the net for the first. If the container runtime is not on a unix socket, the guard says it can only warn.

Engine containers created while the mode is `Stop` also carry an OOM score of +500, so when the kernel does kill, it takes the engine first. Nothing else gets it, and runs created in `Warn` or `Off`, or already running, keep the score they have. A run keeps the score it was created with until it is redeployed, including after you switch Stop off.

In `Warn` mode the agent looks at the node's containers and processes every 10 s while memory is not short, and every 2 s once available memory is under the clear level or a warning is open (in `Off` it does not look at all). The warning event also records which run Stop would have chosen and why, or why none (`would_stop`, `would_stop_why`), and nothing else: nothing is stopped. It is evidence for deciding whether to turn Stop on.

### Memory the system holds

DGX OS ships a full desktop, and on unified memory every megabyte a background service holds is one the model cannot have. **Settings → Nodes → Clean-up checks** chooses which of nine items each node's doctor checks. Applying one is a click on one node's doctor, with a **Restore** beside it. Nothing is applied from Settings.

| Item | What it frees | What you lose |
|---|---|---|
| Desktop session | about 1 GiB with a user logged in | an attached monitor shows a text console. SSH and the control plane are not affected |
| Bluetooth | the Bluetooth daemon | Bluetooth keyboards and audio |
| Printing | the print server and printer discovery | printing from the node |
| Snap daemon | snapd and its refresh timers | installed snaps stop updating, and a service a snap runs stops |
| DGX dashboard | up to 850 MiB at its update check | the dashboard page |
| Firmware refresh timer | the daily firmware metadata check | automatic firmware update checks. `fwupdmgr` still works by hand |
| Watermark boost | up to 0.87 GiB the kernel holds back after fragmentation | nothing measurable on a node that serves models |
| Swappiness | engine memory the kernel would swap out while it still holds file cache | file cache goes first, so a model may be read from disk again |
| Boot splash | the boot splash | advice only: a GRUB edit and a reboot, done by hand |
| Display memory | memory the firmware reserves for a screen | a tip, on a GB10 with no desktop: nothing is written. The setting is in the UEFI menu, Advanced > Advanced Menu > Platform Configuration > Display Reserved Memory (Auto, 0.5, 1, 2 (the default) or 4 GB), and needs a restart. NVIDIA recommends 0.5 GB when headless; a value too small can break a connected display. See [NVIDIA's UEFI settings](https://docs.nvidia.com/dgx/dgx-spark-uefi/advanced-tab.html) |

The desktop and snapd ask first. The snapd confirmation lists every snap that would stop updating. Nothing is uninstalled. Read [the doctor](doctor.md) for how a repair picks its way in.

### Node events

The **Events** tab of a node's page is what the host itself reported: GPU Xid errors and throttling, OOM kills, reclaim stalls and RDMA registration failures. Each has the process and, where there is one, the container and the run. Counters tell you something happened. This says what, when and to which process. A kill at 03:00 is still there at 09:00.

The control plane reads each node's agent every five seconds and stores every event once, up to 1000 per node and 30 days. A restart of the agent, the helper or the control plane neither loses events nor repeats them. When events were lost before they were read, the list says *events were missed here* and why. A node that cannot be asked says **Not reachable**, which is different from having nothing to report.

The list shows 25 events at a time, with **Newer** and **Older**. **Search events** looks through every stored event, for all the words you type: the kind, process, PID, container, run, detail (`reasons=sw_power_cap`) or UTC date (`2026-12-11`).

GPU errors come from the sensor. When it is not watching (no helper binary beside the agent, NVML did not start, or the driver refused), the list says **GPU errors are not being watched on this node** and why. A quiet list never reads as a healthy GPU.

### Health sweep

Failures that matter develop between visits: a clock that drifted, a link that fell to a lower rate, a node that began swapping. Every **Health check interval** (10 minutes by default, set under **Settings → Nodes**), the control plane asks each node's agent for the doctor's light checks and keeps the answer. It never logs in and never repairs.

The node's **Findings** lists what the sweep found, and **Nodes** marks the node with a dot. A node that could not be asked keeps its previous findings and says **Could not ask this node**. It is never shown as healthy. Checks that compare with the last reading, such as swap activity and fabric error counters, report from the second sweep on. A node a run is starting on is left alone until it is up.

The node's **Doctor history** keeps what the doctor found and did: each read that found something, each repair step and how it ran, and who ran it when sign-in is on. It keeps the newest 500 rows per node for 90 days. [The doctor](doctor.md) is how you repair.

### Ending a process

**Kill** on a GPU process works on any node. If the process is inside a container this control plane started, the **container** is stopped. Killing the process inside would leave the container holding its ports and let whatever supervises it start the process again. Otherwise the process is sent a termination signal through that node's agent. The same pid on two Sparks is two different processes, which is why the node is part of the request.

### Internet access

**Internet**, on a node's **Health** tab, says whether its agent can reach the Hugging Face Hub and the image registry the control plane pulls from. **Check now** runs it at once. Any HTTP answer counts as reachable, a 401 included. A host whose certificate the node does not trust still counts as reachable, and the line says *certificate not trusted*.

A node makes this check on its own only while a setting needs the answer: **Download on** set to anything but the control plane, or the image registry turned off. Then it repeats every ten minutes. *Not checked yet* means unknown, never down. The agent follows `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` from its own environment, and the line says when a proxy carried the request.

## What an engine is doing

Every five seconds a sampler reads each running run's own `/metrics` (Prometheus text). A run's page draws it as small charts over the window you pick, up to 30 days (see [History](#history)), or says *Idle* when nothing was asked of the engine in that window. Deleting the run deletes them.

- A run that publishes nothing says why instead of drawing an empty chart: SGLang without metrics turned on, an endpoint that does not answer, or a body nothing recognizes.
- Token rates are worked out from counters. A counter that goes backwards is an engine restart, so that interval is a gap, never a negative spike.
- There are no percentiles, because engines publish histograms only, and a p99 made up from a bucket would be a guess.
- It is not a replacement for Prometheus, which has queries, alerts and years. It is there so you can see last night without setting one up.
- Image and video engines count no tokens. Their page shows requests running, queued and finished.

The metrics each engine publishes are listed in [Engine metrics](../engine-metrics.md).
