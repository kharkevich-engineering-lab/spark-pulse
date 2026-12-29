---
title: The assistant
description: Ask one of your own running models about this installation, and let it do the work.
---

The assistant answers questions about your nodes, runs, models and recipes, and carries out what you ask: start a run, download a model, find out why a run failed. A model that runs on your own machines answers. Nothing is sent anywhere else.

![The assistant beside the Overview](../assets/screenshots/assistant.png)

## Before you start

You need a chat model that is running and can use tools. Its recipe must start the engine with tool calling on. For vLLM that is `--enable-auto-tool-choice` with the `--tool-call-parser` for the model. A larger model follows instructions better than a small one.

With no such run, the panel says so and links to **Recipes**. An earlier conversation stays readable, and you can go on with it once a model runs.

## Ask

Press **Ask** in the page header, or ⌘I on a Mac and Ctrl I elsewhere, as the button shows. The same keys close it. The panel opens beside the page you are on and stays open while you move around. The assistant knows which page that is, so "why did this fail?" works on a run's page.

- **Steps.** Each thing it looks up or does is a line in the answer. Open a line to see what was asked and what came back.
- **Links.** The runs, nodes and recipes it names lead to their pages.
- **Stop** ends an answer. What was said and done so far is kept.
- **Go on** appears when a question took many steps, so it does not run forever.

A model can be wrong. Check what matters on the page itself.

## Choose the model

With one capable run, that one answers. With several, the panel asks which, and the choice under the message box changes it at any time, in the middle of a conversation too. The new model reads the conversation so far, and a line marks where it took over. A run that cannot use tools is listed but cannot be chosen.

To fix a default, set **Assistant's model** in **Settings → General**.

## What it does without asking

| | |
|---|---|
| Runs without asking | Reading anything. Tidying a node's memory, checking whether a node reaches the internet, checking that a model answers, reading the engine list again and clearing the cache of recipe collections. |
| Asks, and you can allow it for the rest of the conversation | Starting a run, downloading or copying a model, pulling or copying an engine image, running a benchmark. |
| Asks every time | Everything else: stopping, deleting, changing a setting, a recipe or a node. |
| Never | Reading or changing a token or a password, installing an agent, and the doctor's repairs. Do those yourself. |

The question shows exactly what will be done. **Approve** does it, once. **Don't**, or writing something else, leaves it undone. A question not answered within an hour lapses. It says so when the run to be stopped is the one answering you.

To be asked before every change, set **Ask before a change** in **Settings → General** to *Every change*.

The assistant uses the same requests as the pages and the [MCP tools](../reference/mcp.md), as the person who is signed in. The rules above are held by the control plane and not by the model, so a text in a log or a model card cannot talk it out of asking.

## History

The clock button lists your conversations. Open one to go on with it, or delete one or all. A conversation is kept for 90 days after its last message, at most 100 for each person.

## Memory

Tell it something worth keeping, such as "remember that spark-02 is for tests", and later conversations know it. **Memory**, beside the conversations, lists all of it. **Forget** removes one. It keeps at most 50 facts.

Switch **Assistant's memory** off in **Settings → General** and nothing is added or used. What was kept stays until you remove it.

## Who sees it

With sign-in on, each person has their own conversations and memory. With sign-in off, everyone who can open the app shares one history and one memory, so do not tell it what others should not read. Both are in the control plane's database, unencrypted, and in its [backups](backups.md).

## Turn it off

The assistant is on by default. Switch off **Assistant** in **Settings → General** and save. The button, the shortcut and its API are then gone. If the control plane is started with `SPARK_PULSE_ASSISTANT_ENABLED=false`, that decides instead and the switch is locked.
