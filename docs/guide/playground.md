---
title: The Playground
description: Try a running model from the app and check that it answers.
---

The Playground sends a request to a run you pick and shows the answer. Use it to see that a new run works, to compare two models by eye, or to try an option before you put it in a recipe.

## Turn it off

The Playground is on by default. To turn it off, open **Settings**, then **General**, switch off **Playground** and save. It applies at once, with no restart. With it off, the page, its API and the **Try it** buttons do not exist.

If the control plane is started with `SPARK_PULSE_PLAYGROUND_ENABLED=false` in its environment, that decides instead and the switch is locked.

With sign-in off, anyone who can reach the control plane can use the Playground to talk to your runs.

## Use it

Open **Playground** in the sidebar, or press **Try it** on a run. The picker lists runs that are ready, each named by model, node and kind. With none running, the page links to **Recipes**. Video and music runs are listed with a note that they come later, because they are long jobs.

Then use the panel for the run's kind:

| Kind | What you can do |
|---|---|
| Chat | Streamed answers with the model's thinking folded apart. **Stop**, **Clear**, and a picture for models that read them. **Options** holds the system prompt, max tokens, temperature and thinking, and says how many differ from the default. Answers are drawn from Markdown: headings, lists, tables, and code in a block with **Copy**. HTML in an answer stays text and a picture it links to is not loaded. The conversation scrolls on its own and follows the answer until you scroll up; **Back to the latest** goes back. Under each answer: first token, tokens a second, and tokens in and out. Enter sends and Shift+Enter starts a new line. |
| Embedding | One or two texts: the number of dimensions, the first values, and how alike two texts are. |
| Decision | A situation and typed questions (choice, yes or no, score), answered as bars. |
| Pictures | A prompt, size, steps and a seed. The seed is new each time unless you set one. The picture has **Save**. A run whose recipe lists [LoRAs](recipes.md#loras) has a **LoRA** picker: choose one and the page offers to put its trigger words in the prompt. You do not have to know how the engine is given a LoRA. Where it is set for every request until the next call (SGLang Diffusion), the Playground sets it and draws as one step, one picture at a time for that run, and a picture with **None** ends the LoRA first. The first picture with a LoRA in a run can take a few minutes while the engine makes room for it. |
| Speech | A text and a voice from the engine's own list, with a player and **Save**. A model that only copies a voice asks for a recording and what it says, or uses the bundled sample. |
| Transcription | A file, or the microphone. The microphone works on https or localhost only. The text has **Copy**. |

## Check this model

**Check this model** sends one small request for what the run serves and answers in plain words:

- **It works.** It adds a note when the model only thought, when the answer was cut short, or when a voice-copying model used the bundled sample.
- **It answered, but it looks wrong**, with why: empty text, a vector of zeros or one that is not numbers, a picture that cannot be decoded, silent audio.
- **It failed**, with the engine's own error.

First-token time, total time and tokens a second are shown where they exist, with what came back ("768 numbers", "512×512 picture", "1.5 s of sound"). A figure that could not be measured is left out, never shown as 0. An MCP client has the same check as `check_model`.

## What is kept

On the server, nothing: it does not store a conversation, a picture or a recording, or write one to the event log or its own logs.

In your browser, what you do. Each run keeps its own conversation, prompts, settings and answers, so they are there when you go to another page and come back, after a reload, and the next day. Pictures stay in a row under the last one: click one to show it again, or remove it. This history is in this browser on this computer only, and anyone who uses the same browser profile can see it.

- The page says how much is kept. **Clear this history** forgets all of it, for every run, after asking.
- One answer larger than 64 MB is not kept: it stays in the page until you leave, and **Save** puts it on your disk. Past 256 MB in all, what you touched longest ago goes first.
- A browser that cannot store (a private window, a full disk) keeps it for the page only.

## Requests go on without the page

A request belongs to its run, not to the page. Start a picture, go to **Runs**, and it finishes: a dot beside **Playground** in the menu says one is under way, and the answer is there when you come back. **Stop** in the panel ends it, and the server then ends its request to the engine. Closing the tab or reloading ends it too.

## Limits

- The browser names a run, never an address. The server finds the run, checks that it is ready and of the right kind, and sends to a fixed path.
- Pressing **Stop**, choosing another run or leaving the page ends the request to the engine at once.
- At most 8 Playground requests run at the same time. The next one is told to wait.
- The server sends no API key to the engine. A run that needs one answers 401, and the page says it needs an API key.
- Requests and answers are size-limited. A request that is too large is refused.
