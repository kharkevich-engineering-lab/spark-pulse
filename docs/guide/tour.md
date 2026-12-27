# A tour of the UI

Every screenshot here comes out of simulation mode, captured by `web/scripts/capture-screenshots.mjs` against a simulated two-node cluster. Re-run it and you get these images again — a page that changes and a screenshot that does not is documentation that lies.

## The shell

A sidebar on the left, in three sections: **Operate** (Overview, Runs, Benchmarks when `benchmarking_enabled` is on, Playground when `playground_enabled` is on, Nodes), **Library** (Recipes, Models, Engines, Mods) and **System** (Settings). An entry is marked for every route it covers, so `/monitoring` marks Nodes. From 900px to 1199px the sidebar is a 64px rail of icons, each keeping its name as a tooltip. Who is signed in, and the way out, sit at its foot when auth is on.

The page header is the top bar: the title, a short description, the search box and the page's own actions. The search box is the command palette (⌘K on a Mac, Ctrl K elsewhere): it deploys a recipe, finds a run, a node or a model, and jumps to a page. Theme and language are in Settings → General.

Under 900px the sidebar folds into a menu button. The menu opens beneath the bar, closes on Escape or on a choice, and the page header stays in the page.

![Runs at phone width](../assets/screenshots/mobile-runs.png)

## Overview

`/` is what the fleet is doing now, on one screen: a card per node with its memory cut by run, the live runs, the recently finished ones and the latest activity. A fleet-level problem is shown once at the top. Everything links to the page that acts on it; the one action of its own is **Deploy**, which opens the command palette.

## Recipes

![Recipes](../assets/screenshots/recipes.png)

A recipe is a model, an engine and its arguments in one file. The row says which engines can serve it, where it came from, whether it runs on this fleet, and whether it fits on one node or wants several. A recipe already running is marked, so you do not deploy a second copy by accident.

The **Source** filter picks All, Bundled, Collections or Custom. **Custom** adds **Your recipe files**: the YAML in `~/.config/spark-pulse/custom-recipes`, each opened in an editor with a delete beside it. **New recipe** writes one. Mods are a page of their own, under Library.

## Runs

![A run's page](../assets/screenshots/jobs.png)

One list of runs, under two pills: **Live** is what is still serving and **Finished** is the history a stopped run becomes. The page opens on Finished when nothing is live. What was measured is the Benchmarks page.

A row is the name and *one* status badge; then the engine, the model, where its ranks landed and the port; then the headline figure and first-word time from its latest benchmark that measured something, how long it has been serving (or when it ended and how long it lasted), and the actions as labelled buttons. While a change is being applied the badge says *Stopping…* or *Deleting*, because a run being torn down is still running until a node says otherwise.

A run's name opens its page (`/jobs/:id`), with the actions in its header and three tabs. **Overview** opens with the figures and the engine's own metrics (requests running, queue depth, KV-cache use, tokens a second), then the resolved engine, image and container and the ranks when there are several or one is unhealthy, beside the latest events. **Logs** is the log, streamed. **Events** is the run's stored timeline, so a run that finished before the page was opened still shows what happened. The metrics window is an hour of five-second samples, held in memory and gone on restart; retention is Prometheus's job.

## Playground

![The Playground, chat](../assets/screenshots/playground.png)

Pick a run that is ready, press **Check this model** for a verdict in plain words, or try it in the panel for its kind. Nothing typed there is kept. See [The Playground](/guide/playground.md).

## Benchmarks

![The Benchmarks page](../assets/screenshots/benchmarking.png)

How fast is each model here? One row per benchmark, newest first: the recipe, its engine and node count, the result in words with its unit (*51.8 tok/s for one user · first word in 0.18 s*, *2.11 s a picture, 1024×1024*), how it moved from the previous benchmark of the same recipe, engine, nodes and settings (*8% faster*, green; *8% slower*, red, whichever way the number went), and when. A running one shows how far it is, a failed one says why in the row, and one that finished but measured nothing says so; it is never counted as a result. Search finds a recipe, engine or model; a filter by kind appears once more than one kind was measured, and *Latest per model* drops the repeats. The whole row opens that benchmark.

![One benchmark](../assets/screenshots/benchmark-detail.png)

A benchmark's page opens on one sentence, then up to four figures, each with what it means and which way is better. A chat benchmark then draws speed against parallel users (all together, and each) and the first word against prompt length, and lists every test it ran. After those: what the node did meanwhile, the settings used (and how tokens were counted), the change against the previous benchmark with a link to it, the stored report, a link to the run, **Run again** with the same settings and **Delete**. The headline is read at a stated condition: one user, the shortest prompt measured. The best total speed names how many users it was reached with.

Tick two or more rows, or pick *Compare with…* on a benchmark, to open `/benchmarking/compare?ids=a,b`. Columns are named by recipe and day (and engine when those match), the first is the base (changeable), figures are grouped (speed, waiting, quality, node) with which way is better, and a figure that is neither better nor worse, such as what the GPU drew, is not coloured. When the benchmarks asked for different things the page lists what differed, because the figures are only like for like when they match. Benchmarks of different kinds are refused in words.

**New benchmark** picks a live run and opens the launcher; **Benchmark** on a live run opens the same launcher with that run already the target. For a chat run it offers three presets that say what they answer and send the tool's own parameters: *Quick check* (one user), *Several users* (1, 2, 4 and 8) and *Long context* (prompts up to the run's own context limit, off when the recipe states none). Each says roughly how long it takes when an earlier benchmark of the recipe allows an honest guess, and *Advanced* edits the parameters. It warns that a benchmark sends real requests to a run other people may be using. For a run that serves pictures or clips it asks instead how many to make and at what size and step count; for embeddings how many requests, of how many texts of what length; a speech run is asked for phrases, a voice and a language; a transcription run for which recording and which API; a music run for songs, length, style and lyrics; a decision run which questions and how big a batch.

The page is there when `benchmarking_enabled` is on; with it off `/benchmarking` goes to Overview.

## Nodes

`/cluster` is every node in one table; `/monitoring` opens the same page.

![Nodes: the registry](../assets/screenshots/fleet.png)

A row is the node's name and state, its address, its **Role**, its memory cut by run, its GPU and temperature, and its agent's version with *update available* when the binary is not the one this control plane ships. A dot marks a node the health sweep found something on. Anything the fleet diagnostic says about one node, a duplicate machine-id say, is a line under its name.

The **Role** says what each node is for: `gpu`, `control-only` (the control node, kept off the GPU work), `control + gpu`, or `not schedulable`.

**Add node** takes an address. **Join a node** prints a command to run on a node the control plane cannot log into. A node that joined that way waits under **Awaiting approval** until you **Admit** or **Deny** it. Discovery *offers* what it found over mDNS and nothing is required to come from it: **Find nodes on the network**, at the foot of the page, is where you look when a node you expected is not in the list. The **ConnectX fabric** section is there too.

What is *running* on these nodes is on Runs; this page is about the nodes.

### A node's page

![One node's page](../assets/screenshots/fleet-monitoring.png)

A node's name opens its page (`/cluster/:id`), read top to bottom:

- **The stat strip**: memory used of the total, cut by run; GPU utilization, temperature and power; the container runtime; and **Contiguous free**, how much free memory is in blocks of 2 MiB or more.
- **Findings**, when there are any: what the health sweep and the fleet diagnostic say about this node.
- **Charts** of each GPU's utilization and temperature since the page was opened (up to an hour, kept in the browser only).
- **Pressure**: memory pressure and reclaim stalls over the last hour.
- **GPU processes**. A process names the run holding it; anything else is *untracked*.
- **Host memory and disk**.
- **GPU**: clocks against their maxima, the performance state, ECC, energy, the PCIe link and the driver, where NVML answers. A throttle fault is a chip here and a line in Findings.
- **Fabric ports**, with the node's interfaces.
- **Helper**: each of the privileged helper's units and its state.
- **Schedulable**: off keeps new runs off this node and leaves the ones already on it alone. The server refuses to switch off the last node that takes runs, and says why beside the switch.
- **Internet**: whether the node reaches the Hugging Face Hub and the image registries, with **Check now**.
- **Doctor**: **Run checks** logs into the node, so it runs only when asked. **Show history** lists what it found and repaired before.
- **Events**: what the host reported, GPU Xid errors and throttling, OOM kills, reclaim stalls, RDMA registration failures.

Three things the page is careful about:

- **A GB10 reports no GPU memory.** `nvidia-smi` returns `[N/A]` because the pool is unified, so the page draws the node's memory, not an empty GPU bar.
- **A node that could not be asked** says *Could not be asked*. A missing reading and an idle node look identical, and only one of them is fine.
- **Kill** on a GPU process stops the container when the process is in one of ours (killing the process inside would leave the container holding its ports), and otherwise signals the process on the node that has it.

## Library

![Library — the models catalogue, with the caches under it](../assets/screenshots/library.png)

Engines, models, recipes and mods are the same kind of thing — sources offer them, a catalogue lists what is offered, and some of it is held — so every Library page has the same two sections. **Catalogue** lists every item with one state (*On nodes* or *Installed*, *Partial*, *Getting*, *Available*, *Update*, *Local*, *Removed upstream*, *Unknown*), the same filters in the same order (All · On nodes or Installed · Available · Updates), and one action per row. **Sources** is where that kind comes from, edited beside what it fills and saved on its own. The section is in the address (`/recipes#sources`), and the header's one button follows it: get one, or add a source. `/cache` opens Models at the caches; `/oci` opens Recipes' sources.

### Models

The Hugging Face cache as a catalogue: what is downloaded, how big, at which revision and in what precision. Downloads run with progress you can watch, and a download started because a deploy needed it says which run is waiting.

**Where** is the column the page was missing. A model on one of four nodes and a model on all four are different answers to "can I delete this", and the row now gives one: *2 of 2 nodes*, *spark-b only*, *partial on spark-b* — a snapshot copied without its blobs, which is worse than none because it deploys and then fails on a shard nobody notices — or *not checked*, for a node that could not be asked. Silence is never read as absence.

Replicate and Remove both name the nodes they touch before they touch them; the delete dialog preselects the nodes presence says hold a copy, because a node without one has no disk to reclaim.

Below the table, the caches an engine fills on a Spark's disk — Hugging Face, vLLM, FlashInfer, Triton — with their sizes and a way to empty one. They are a section rather than a page: a cache is a line item under the catalogue it belongs to.

### Engines

![Library — engines](../assets/screenshots/library-engines.png)

An engine is a plugin plus a published image, and this page is both: what each engine supports, whether this cluster has its image, at which digest, and whether the tag now resolves to a newer one. Expanding a row asks every node whether it holds that image — *unknown* for a node that could not be asked, never *absent*, because "we could not ask" is not a reason to pull 26 GB again.

The switch beside a badge enables or disables the engine, next to the image it gates. Copying an image to other nodes asks which ones now, rather than sending 26 GB to every node behind a button whose label said *every*.

### Recipes and collections

Recipe collections published as OCI artifacts are a **source** of recipes, beside the bundled set and your own directory. Their recipes sit in the one catalogue with the installed ones: *Available* (Install), *Update* (Update), *Local* for one edited here (updating asks first, because it overwrites the edits), *Removed upstream* for one the newest version no longer ships. **Update all** leaves local edits alone and says how many it skipped. Uninstalling is a row action, with every other way a recipe leaves.

Recipes ▸ Sources lists each registry with whether it answers — an unreachable registry is why a collection's recipes are missing, and the fix sits beside the symptom — its collection and version, Test, Enable, Edit and Remove, and the auto-update switch.

## Settings

![Settings](../assets/screenshots/settings.png)

Every setting in the product, in five sections over one form, the section in the address (`/settings#access`). The search box above them filters settings across all five, inside **Advanced** too. One save bar appears once the form has changed, counts what is unsaved and writes only what you changed, whichever section it was changed in. Leaving the page with changes unsaved asks first.

Every row has a name, one line on what it changes and its unit beside the input. When its value is not the default it also shows the default and a reset for that row. A row says when a change reaches a run: from the next run, the next image pull, the next health check, or as soon as it is saved. A row whose value the environment fixes names the variable and cannot be edited. A duration is read in minutes when it is whole.

- **General**: theme and language (kept in this browser and never sent to the server), the Hugging Face token (written to a 0600 file and only ever shown masked) and the Benchmarks page switch.
- **Runs**: the port range, how long a run may take to become ready, how long finished runs are kept, the memory check before a start and its wait, compaction, and the network check on mods. Under **Advanced**: the profile every engine container is started with (privileged, memory and swap, `/dev/shm`, process and file limits), the cache directories mounted into each one, the image pull stall timeout and lazy NCCL communicators.
- **Nodes**: agent auto-update, the health check interval, where the image registry runs, and the node clean-ups the doctor checks (**Enable all** there turns on the clean-ups and nothing else). Under **Advanced**: the stall event threshold.
- **Access**: whether sign-in is on, the external address and the allowed origins, and MCP: the endpoint with a copy button, the command that points an assistant at it, snippets for other clients, the connected clients while sign-in is on, and the tool count, with the tools in a searchable list that stays folded until opened. `/mcp` redirects here.
- **About**: the version, the database, the configuration file, the web UI port, the control agent, and which values the environment fixes. Read-only, because a browser that could change these would be the way past every other check. Passwords in a database URL come back stripped.
