---
title: The Playground
description: Try a running model from the app and check that it answers.
---

The Playground sends a request to a run you pick and shows the answer. Use it to see that a new run works, to compare two models by eye, or to try an option before you put it in a recipe.

## Turn it on

The Playground is off by default. With it off, the page, its API and the **Try it** buttons do not exist.

Open **Settings**, then **General**, switch on **Playground page** and save. It applies at once, with no restart.

If the control plane is started with `SPARK_PULSE_PLAYGROUND_ENABLED` in its environment, that decides instead and the switch is locked. Use it to switch the Playground on or off from outside.

With sign-in off, anyone who can reach the control plane can use the Playground to talk to your runs.

## Use it

Open **Playground** in the sidebar, or press **Try it** on a run. The picker lists runs that are ready, each named by model, node and kind. With none running, the page links to **Recipes**. Video and music runs are listed with a note that they come later, because they are long jobs.

Then use the panel for the run's kind:

| Kind | What you can do |
|---|---|
| Chat | Streamed answers with the model's thinking folded apart. **Stop**, **Clear**, and a picture for models that read them. **Options** holds the system prompt, max tokens, temperature and thinking, and says how many differ from the default. Code is drawn in a block with **Copy**. Under each answer: first token, tokens a second, and tokens in and out. Enter sends and Shift+Enter starts a new line. |
| Embedding | One or two texts: the number of dimensions, the first values, and how alike two texts are. |
| Decision | A situation and typed questions (choice, yes or no, score), answered as bars. |
| Pictures | A prompt, size, steps and a seed. The seed is new each time unless you set one. The picture has **Save**. |
| Speech | A text and a voice from the engine's own list, with a player and **Save**. A model that only copies a voice asks for a recording and what it says, or uses the bundled sample. |
| Transcription | A file, or the microphone. The microphone works on https or localhost only. The text has **Copy**. |

## Check this model

**Check this model** sends one small request for what the run serves and answers in plain words:

- **It works.** It adds a note when the model only thought, when the answer was cut short, or when a voice-copying model used the bundled sample.
- **It answered, but it looks wrong**, with why: empty text, a vector of zeros or one that is not numbers, a picture that cannot be decoded, silent audio.
- **It failed**, with the engine's own error.

First-token time, total time and tokens a second are shown where they exist, with what came back ("768 numbers", "512×512 picture", "1.5 s of sound"). A figure that could not be measured is left out, never shown as 0. An MCP client has the same check as `check_model`.

## What is kept

Nothing. A conversation, a picture or a recording lives in the page and is gone when you leave it. The server does not store it or write it to the event log or its own logs.

## Limits

- The browser names a run, never an address. The server finds the run, checks that it is ready and of the right kind, and sends to a fixed path.
- Pressing **Stop**, choosing another run or leaving the page ends the request to the engine at once.
- At most 8 Playground requests run at the same time. The next one is told to wait.
- The server sends no API key to the engine. A run that needs one answers 401, and the page says it needs an API key.
- Requests and answers are size-limited. A request that is too large is refused.
