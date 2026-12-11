# The doctor

The doctor answers one question about a node: why is it not working, and who can fix it. It is a button on the node's page (**Run checks**), a background sweep that keeps a light version of the same reads, and a history of what it found and did. This page is the one place that lists what it checks, which privilege each repair takes and how a repair picks its way in.

## Reading the dialog

Findings are grouped by **category**: agent, container runtime, GPU, fabric, host, kernel and identity, and Other for a check the catalogue does not hold. Each group's header carries the worst status in it and its count; the worst group is first, and inside a group the worst finding is first. What passed or was not looked at stays folded in one row (*n more checks*) and opens grouped the same way.

Every finding says who can fix it:

- **Fixable from here.** Some transport can carry the repair out on this node.
- **Needs a decision.** The repair is real but destroys something or needs a reboot, so a person chooses (a kernel setting, re-enrolment).
- **Needs someone on that node.** A dead disk, a daemon that will not start, a wrong clock with no way to set it.

Two things are known before anything is clicked, from the plan the diagnosis returns (`repairs_plan`, one entry per actionable finding):

- **The sudo password is asked for only when it will be used.** The field appears when the plan has an SSH step that needs one, and when the helper itself has to be installed over SSH, or a node clean-up or a kernel setting is on offer (those are named by a click and have no plan entry). Once shown it stays, with what was typed, across a repair's answer. A node whose repairs all ride the helper never sees it.
- **A reboot is a banner.** A setting that is written and waiting for a reboot, and a repair that was applied and only takes effect after one, are a single line above the findings. It clears when a later read puts the node's boot time after the one it was waiting on. The doctor never reboots a node.

After a repair, **What was done** lists each step with *how* it was carried out: **by the helper**, **over SSH**, or **run this yourself** (the line is in the step's detail). A step that is only a re-check names none. The node page's **Doctor history** is a disclosure under the findings; it is read only when opened.

## Where the answers come from

Opening a node's row runs the doctor and shows what it found under that row, beside what the machine's ConnectX ports are doing. A diagnosis changes nothing, so it needs no second button, and it no longer covers the list of machines it is about.

The doctor asks why a node is not working. It reads only — the hub already knows the agent's liveness, version and what its Docker daemon answered, and the host checks (the unit, lingering, the docker socket, disk, clock) are read through the node's own agent, so they need no SSH login and work on the control node too. Only the checks that need a login (identity files, reachability from the node) use the control plane's key over SSH, and the whole set falls back to SSH when the agent is down. Every finding says which of three kinds it is: fixable from here, needs a decision (re-enrolment destroys identity, so a program never does it), or needs someone on that machine (a dead disk, a daemon that will not start, a wrong clock).

### Categories and checks

| Category | Checks | Tier |
|---|---|---|
| agent | `unit`, `linger`, `agent-privilege` | light, full for `agent-privilege` |
| runtime | `docker-socket` (the daemon, its group, a damaged BuildKit database) | light |
| gpu | `gpu-driver`, `gpu-toolkit`, `gpu-persistence`, `gpu-xid` | light, full for `gpu-xid` |
| fabric | `fabric-ports`, `fabric-mtu`, `fabric-errors`, `fabric-registry`, `fabric-peer` | light, full for `fabric-peer` |
| host | `disk`, `clock`, `time-sync`, `model-disk`, `docker-storage`, `swap`, `nvme-health`, `versions` | light |
| kernel | `kernel-known-issues`, `cma-signature` | light |

Checks of the **light** tier are cheap and run in the health sweep; **full** ones run when somebody runs the doctor. Every catalogued check runs as the agent's own user: none needs root. A few findings are written by hand and sit under Other: the helper's units, engine cache ownership, the node clean-ups and the identity files over SSH.

One check is about the upgrade rather than the machine: **engine cache ownership**. Engines ran as root until 1.28.2 and run as the operator now, so a node that deployed before then has root-owned files under `~/.cache/vllm`, `~/.cache/flashinfer`, `~/.triton`, `~/.tilelang` and `~/.cache/huggingface`, and the next deploy fails with `Permission denied` on a temp file inside one of them. The doctor names the directories and the counts, repairs a peer with `chown -R`, and on the control node — which it reads over that node's own agent and never repairs over SSH — hands you the `sudo chown -R $USER …` line to run there.

The doctor also looks at **node clean-up**: the desktop, Bluetooth, printing, snapd, the DGX dashboard, the firmware refresh timer, the kernel's watermark boost and the boot splash (advice only), all memory a model could have. It looks only at the items selected in Settings → Memory, and changes one only when you click Apply on that node's row. [The monitoring guide](monitoring.md#memory-the-operating-system-holds) has each item, what it costs and how to undo it.

The doctor also reports the **privileged helper**, one finding per unit: `serve` (eBPF events and privileged reads) and `actions` (memory compaction and root repairs) are separate services, so one can run while the other does not. A helper that was never installed is information, not a fault: the node keeps working and the finding says what it goes without. A unit that is stopped, speaks another protocol, refuses the agent or is out of date warns. A node whose agent is too old to ask is reported as not read, never as absent. The repair never installs the helper; the dialog has its own **Install the helper** button, which re-runs the install over SSH once for both units and then checks again. It is offered only where it can run: not on the control node (run `spark-pulse install-helper` there), not without an SSH login and a sudo path, not for a root agent, and not over a helper newer than the one shipped (reinstall with `force_helper`). On a node enrolled without SSH, re-run its join command with `--helper`. The node's page shows the same lines under Helper, with the command and a copy button on the control node.

The doctor knows **kernels with a reported regression**. `spark_pulse/agent/known_issues.yaml` is a table of rows (id, kernel regex, optional architecture and driver range, severity, source URL, remedy, an optional fix) that ships with the package and is never fetched; a release can update it without code. Two checks read it from one typed `kernel` reading the agent takes (release, `/proc/version`, `CmaTotal` and `CmaFree`, `/proc/cmdline`, the uptime and the GRUB drop-in): `kernel-known-issues` names every row that matches a kernel (the worst leads, the others are named in it) the table lists, and `cma-signature` names `CmaTotal: 0 kB` beside at least 1 GiB of `CmaFree` on an aarch64 NVIDIA kernel with neither `kho=off` nor `cma=` on its command line. A finding says *known regression* and cites the source URL; it never says what caused it, because the thread it comes from does not. After seven days of uptime it adds that a reboot cleared this before. The fix is a **decision**: `kho=off` needs a reboot, and a person chooses between it and a kernel rollback (the doctor does not roll a kernel back). Naming `kho-off` in a treat's `apply` writes `/etc/default/grub.d/99-zz-kho-off.cfg` and runs `update-grub` (helper `SetKernelCmdlineSnippet`: through the helper only while sign-in is on, then SSH with sudo, then the lines to run by hand: the apply and the removal are separate, every command pastes on its own, and the reboot is a warned step of its own, never chained, which on the control node says it takes the control plane down); naming it in `restore` removes it. **Nothing here reboots the node.** Until someone does, the finding reads *applied, waiting for a reboot* (the file is there and `/proc/cmdline` does not carry the word yet), and it turns ok once the running kernel has it. A `kho=off` on the command line with no drop-in of ours is *set outside Spark Pulse*: ok, with nothing to apply or remove. Over SSH the drop-in's prior state is read first and put back exactly if `update-grub` fails; an undo that cannot run is reported as `partial:`.

## Repairs, and how one picks its way in

**Repair what is fixable** acts only on `fixable-here` findings and checks again afterwards; it never touches a node clean-up, a kernel setting or the helper install, which are each named by a click of their own. Each repair has an ordered list of transports and takes the first one available on that node: It is the one button that changes anything, and and each repair says what it did — a docker-group add now restarts the user's service manager so the group is in effect, rather than sending you to log in again. The control node is diagnosed the same way over its own agent, but not repaired over SSH: upgrade and restart the control plane instead.

1. **The helper.** The node's privileged helper does the root step itself (`EnableLinger`, `AddAgentUserToGroup`, `MoveAsideBuildkitDb`, `RestartDocker`, `SetTimeSync`, `SetKernelCmdlineSnippet`, `ChownEngineCaches`, `SetGpuPersistence`, `SetTuning` and `SetConsequentialTuning`). It needs no password and no SSH login. It is used only when the node's helper offers the action. **A disruptive repair** (one that restarts Docker or the user manager, rewrites group membership, moves a database aside or writes a kernel setting) rides the helper **only while sign-in is on**: with it off, anyone who can reach the API counts as the operator, so such a repair stays a decision, and the finding says so.
2. **SSH with sudo.** The control plane's key logs in as the registry's SSH user and runs the same step under `sudo`, with the password typed into the dialog or none when the agent's sudoers drop-in is installed. It needs an SSH user, and a sudo path when the step needs root.
3. **A line for a person.** When neither is available, the finding becomes `needs-a-human-on-that-machine` and carries the exact line to run there.

**With no helper** installed (or one that does not offer the action) the order is simply SSH, then the line: **The control node** is never logged into over SSH: it takes the helper when it has one, and otherwise hands you the `sudo` lines. A transport that turns out unusable at the moment of the step (the helper says it is unavailable, the login drops) falls through to the next one, and the step's `via` records the one that actually ran.

## The sweep and the history

The health sweep asks each node for the light checks through its agent on an interval (Settings, Features), never logs in and never repairs. A node that could not be asked keeps its last findings and says so, with how old they are: stale is never shown as healthy. See [monitoring](monitoring.md#health-sweep).

The **Doctor history** keeps, per node, a read that found something or whose results changed, each treat, each repair step with its `via`, and the sweep's status changes, with who ran it when sign-in is on. The newest 500 rows per node are kept, for 90 days, and removing a node removes them. A treat that failed before it reached the node (no connection) is recorded as *nothing was changed*. The read behind **Run checks** records its history row in the background and never holds the dialog.

## API

The API is `GET /api/nodes/{id}/doctor` (diagnose) and `POST /api/nodes/{id}/doctor` (treat). A treat names the clean-ups to change in `apply` and `restore`; without them it never touches one. `apply` may also name `helper`, which installs the privileged helper and is the only way it is installed. `force` is a list of check ids (`["docker-socket"]`) whose Docker restart goes ahead over what it still runs; `force: true` answers 400.

`GET /api/nodes/{id}/doctor/history` returns the kept history, newest first (`limit`, `before_seq`); the MCP tools are `diagnose_node`, `treat_node` and `get_node_doctor_history`. The text of a finding's `detail` and `remedy` is written by the control plane in English and is not translated; the dialog's own words are.
