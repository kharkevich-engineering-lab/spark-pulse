---
title: A tour of the UI
description: Every page of the app in a few lines, with a link to the guide for each.
---

The pictures here come from simulation mode, captured by `web/scripts/capture-screenshots.mjs` against a simulated two-node cluster.

## The shell

A sidebar on the left in three sections: **Operate** (Overview, Runs, Benchmarks, Playground, Nodes), **Library** (Recipes, Models, Engines, Mods) and **System** (Settings). Benchmarks appears only when it is turned on, and the Playground when it has not been turned off. A page keeps its sidebar entry marked for every address it covers.

The page header is the top bar: the title, a short description, the search box and the page's own actions. The search box, an icon on a narrow window, is the command palette (⌘K on a Mac, Ctrl K elsewhere). It opens a recipe, finds a run, a node or a model, and jumps to a page. **Ask**, beside it, opens [the assistant](assistant.md) next to the page (⌘I or Ctrl I). Theme and language are in **Settings → General**.

**Fold the sidebar**, at its foot, shrinks it to a rail of icons, each with its name as a tooltip. The choice is kept in this browser. From 900 to 1199 px it is that rail by itself. Under 900 px it folds into a menu button that opens beneath the bar.

![Runs at phone width](../assets/screenshots/mobile-runs.png)

## Overview

`/` is what the fleet is doing now on one screen: a card per node with its memory cut by run, the live runs, the recently finished ones and the latest activity. A fleet-level problem is shown once at the top. Everything links to the page that acts on it. The one action of its own is **Deploy**, which opens the command palette.

![The Overview](../assets/screenshots/overview.png)

## Recipes

![Recipes](../assets/screenshots/recipes.png)

The catalogue of recipes, with filters and **New recipe**. **Quick deploy** on a row starts a recipe with its defaults. **Deploy**, or the row itself, opens the recipe's page, where you choose the nodes, read the preview, deploy or customize it. [Recipes](recipes.md) has finding, installing from a collection, editing and mods.

## Runs

![A run's page](../assets/screenshots/jobs.png)

One list under two tabs: **Live** is what is still serving, and **Finished** is the history a stopped run becomes. A row is the name and one status badge, then the engine, the model, where its ranks landed, the port, the headline figure from its latest benchmark, how long it has been up, and its actions. A run being torn down reads *Stopping…* or *Deleting*.

A run's name opens its page with three tabs. **Overview** has the figures, the engine's own metrics (requests running, queue depth, KV-cache use, tokens a second), the engine, image and ranks, and the latest events. **Logs** is the log, streamed. **Events** is the stored timeline, so a run that finished before you opened the page still shows what happened. [Deploying a model](deploying.md) and [Monitoring](monitoring.md#what-an-engine-is-doing) go further.

## Playground

![The Playground, chat](../assets/screenshots/playground.png)

It is on by default. Pick a run that is ready, press **Check this model** for a verdict in plain words, or try it in the panel for its kind. Nothing typed there is kept. [The Playground](playground.md).

## The assistant

![The assistant beside the Overview](../assets/screenshots/assistant.png)

One of your running models, beside any page. It answers about this installation and does what you ask, and it asks first before a change that matters. It keeps your conversations and what you tell it to remember. [The assistant](assistant.md).

## Benchmarks

![The Benchmarks page](../assets/screenshots/benchmarking.png)

One row per benchmark, said in words, with how it moved from the previous one. A benchmark's page has the sentence, the figures and what they mean, charts of speed against users and of the first word against prompt length, and the node's own readings. Two or more can be compared. [Benchmarks](benchmarks.md).

![One benchmark](../assets/screenshots/benchmark-detail.png)

## Nodes

![Nodes: the registry](../assets/screenshots/fleet.png)

`/cluster` is every node in one table: name and state, address, **Role**, memory cut by run, GPU and temperature, and the agent's version. A dot marks a node the health sweep found something on. **Add node** takes an address. **Join command** prints a command to run on a node the control plane cannot log into, and a node that joined that way waits under **Awaiting approval** until you **Admit** or **Deny** it. **Scan** looks for machines announcing themselves on the network. **This host's network** at the foot of the page shows the control plane's own interfaces and RoCE devices. The **ConnectX fabric** section is there too. [Nodes and the cluster](nodes.md) and [Joining a node](joining.md).

### A node's page

![One node's page](../assets/screenshots/fleet-monitoring.png)

A node's name opens its page (`/cluster/:id`). The figures stay at the top: memory by run, GPU use, temperature, power and **Contiguous free**, with **Tidy memory**. Under them are five tabs, each with an address of its own (`?tab=health`):

| Tab | What is there |
|---|---|
| **Overview** | **Findings**, first when there are any, the **History** charts, **GPU processes** and the **Schedulable** switch. |
| **Health** | The doctor and its history, internet access, the helper's units and **Pressure**. The number on the tab is how many problems are open. |
| **Storage** | The disks, and this node's caches with **Clean**. |
| **Hardware** | The GPU and its limits, and the fabric ports with their traffic. |
| **Events** | What the host reported. |

[Monitoring](monitoring.md) says how to read each, and [the doctor](doctor.md) how to repair.

## Library

Recipes, models, engines and mods are the same kind of thing: sources offer them, a catalogue lists what is offered, and some of it is held. Each Library page has a **Catalogue** and a **Sources** tab, and the tab is in the address (`/recipes#sources`). Models has a third, **Caches**.

### Models

![Library: models](../assets/screenshots/library.png)

What is downloaded, what each model serves, how big, at which revision, and **Where**: which nodes hold a verified copy. Downloads, copying between nodes, and delete are here, and the caches engines fill on each node are under **Caches**. [Models](models.md).

### Engines

![Library: engines](../assets/screenshots/library-engines.png)

What each engine supports, whether this cluster has its image, and whether the tag now points at a newer one. [Engines](engines.md).

### Mods

A mod is a script applied inside a container before the engine starts. The page lists them, with **New mod**. [Recipes](recipes.md#mods).

## Settings

![Settings](../assets/screenshots/settings.png)

Every editable setting in five sections over one form, with search and one save bar. [Settings](settings.md).
