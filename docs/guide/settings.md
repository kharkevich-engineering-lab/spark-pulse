---
title: Settings
description: What the five sections of the Settings page are for, and when a change takes effect.
---

**Settings** holds what an operator changes on a running control plane, in five sections: **General**, **Runs**, **Nodes**, **Access** and **About**. The section is in the address, so `/settings#access` opens Access. The full list of keys, their types and their environment variables is in [Configuration](../reference/configuration.md).

## How the page works

- **One form.** Change rows in any section. A save bar appears with the count of unsaved changes, and **Save** writes only the rows you changed. Leaving the page with unsaved changes asks first.
- **Search.** The box above the sections filters settings across all five, and inside **Advanced** too.
- **Each row** has a name, one line on what it changes and its unit beside the input. When the value is not the default, the row shows the default and a reset for that row. A duration has its unit beside it, and the unit can be changed.
- **When it applies.** A row says it: from the next run, the next image pull, the next health check, the next clean-up of old runs, or as soon as it is saved.
- **Fixed by the environment.** A row whose value an environment variable decides names the variable and cannot be edited. **About** lists those variables.
- **Only what your machines can use.** A row for Linux machines or for a DGX Spark carries that tag. When no machine of yours can use it, the row is left out, unless its value was changed. A machine whose kind is not known hides nothing.
- **Advanced** folds away the rows most installs never touch.

Settings are kept in `~/.config/spark-pulse/settings.json`, and secrets in `secrets.json` beside it, readable by you only. Both are the control plane's own files. With several control planes on one database, they live in the database instead ([HA](ha-runbook.md)).

## General

**This browser** has the colour theme and the language. Both are kept in this browser and are never sent to the server. A French interface leaves recipes, logs and what engines report in their own language.

The rest are for the control plane:

| Row | What it does |
|---|---|
| **Hugging Face token** | Lets runs download gated or private models. It is written to a file only you can read, and only its last four characters are ever shown. |
| **Keep history for** | Stopped and failed runs, finished downloads and past scheduled deploys are removed after this. 7 days by default. 0 keeps them forever. |
| **Check for new releases** | Asks PyPI whether a newer Spark Pulse is out, and marks the version in the corner when one is. Asked only while the console is open, at most every six hours. On by default. |
| **Upgrade from the console** | Lets the release dialog and `spark-pulse upgrade` install a new release and restart the control plane ([Upgrades](upgrades.md#from-the-control-plane-itself)). On by default. |
| **Benchmarks** | Turns the [Benchmarks](benchmarks.md) page and its API on or off. |
| **Playground** | Turns the [Playground](playground.md) page and its API on or off. |
| **Assistant** | Turns the [assistant](assistant.md) and its API on or off. On by default. |
| **Assistant's model** | The run that answers. Automatic uses the only one that can, or asks you which. |
| **Ask before a change** | *Risky changes* (the default) lets it tidy and check without asking. *Every change* asks each time. |
| **Assistant's memory** | Lets it keep facts you tell it for later conversations. On by default. |

These apply as soon as they are saved. An environment variable that fixes one locks its switch.

## Runs

How a run starts. Changes apply from the next run unless the row says otherwise.

| Row | What it does |
|---|---|
| **Port range** | A run that names no port gets a free one from here. 9000 to 9100 by default. |
| **Start timeout** | How long a run may take to answer its readiness check before it is called failed. 15 minutes by default. Raise it for a large model on a cold disk. |
| **Mods that download files** | Allow, warn and still run, or refuse a mod whose `run.sh` calls `curl`, `wget` or `pip`. It does not stop a mod that downloads another way. |
| **Check memory before a start** | Waits for free memory, dropping caches if needed, before a run starts. On by default. |
| **Longest wait for memory** | How long that wait lasts before the run fails. 90 seconds by default. 0 checks once. |
| **Tidy memory before a start** | Drops the file cache and joins free memory into larger blocks, on nodes with nothing running. Off by default. The helper does it where installed, otherwise the agent needs its sudo rule. |
| **Also tidy when another model is running** | Does the same beside a running model, only when the node has no large free block left. The running model may pause for a moment. Off by default. |

**Containers** has the profile every engine is started with: privileged mode and a memory limit. Its **Advanced** part has the process limit, the open file limit, the cache directories mounted into each container, the image pull stall timeout and lazy NCCL communicators. Leave them unless an engine's documentation says otherwise. A Mac runs engines without a container, so an install of Macs only does not show these rows.

## Nodes

How the machines are kept.

| Row | What it does |
|---|---|
| **Update agents automatically** | Keeps each node's agent on the version this control plane ships, over its own connection. On by default. |
| **Health check interval** | How often each node's light checks are read. 10 minutes by default. 0 turns it off, otherwise between a minute and a day. It repairs nothing. |
| **Memory guard** | Off, warn, or stop the run that is using up a node's memory before the node freezes. Warn by default. [Monitoring](monitoring.md) says when it acts. |
| **Stall event threshold** | Under **Advanced**: a single memory stall at least this long (500 ms by default) is recorded as a node event. |

**Clean-up checks** lists what each node's [doctor](doctor.md) looks for: the desktop session, Bluetooth, printing, the snap daemon, the DGX dashboard, the firmware refresh timer, the memory watermark boost, swappiness and the boot splash. On unified memory, every megabyte a service holds is one the model cannot have. Switching an item on means *check this*. It adds a finding to each node's doctor. Nothing is applied from Settings. You apply an item on one node's doctor, and each item has a **Restore**. **Enable all** turns on these items and nothing else. The default is none.

**Set on each machine** links to what differs from machine to machine and is kept on the node's own page: the GPU clock limit of a machine with an NVIDIA GPU, and the GPU memory limit of a Mac.

## Access

Who can reach this control plane, and how a client drives it.

- **Sign-in.** Whether the interface and the API ask who you are. With it off, anyone who can reach the address can use it. A browser on another site is still refused. It is fixed by the environment. See [Authentication](../authentication.md).
- **External address.** Pins the sign-in redirect. Empty means it is worked out from the request.
- **Allowed origins.** The browser origins that may call the API. Never a wildcard.
- **MCP.** The endpoint with a copy button, the command that points Claude Code at it, snippets for other clients, the connected clients while sign-in is on, each with when its access was last renewed and a **Disconnect** that asks first, and the tools in a searchable list. `/mcp` redirects here. [MCP](../reference/mcp.md) is the reference.

## About

Read-only: the version, the database, the configuration file, the web UI port, whether this machine also runs models (the control agent), and which values the environment fixes. A browser that could change these would be the way around every other check. A password in a database URL is not shown.

## Settings that live elsewhere

The sources for each library kind are on their own pages, beside what they fill, and save on their own:

- **Recipes → Sources**: OCI registries and auto-update. [Recipes](recipes.md#install-from-a-collection)
- **Models → Sources**: where a model is downloaded from, where downloads run, how models move between nodes, and whether a recipe may delete files. [Models](models.md#sources)
- **Engines → Sources**: the engine indexes, the default engine and where the image registry runs. [Engines](engines.md#where-images-come-from)
