# The Playground

Try a running model from the app, and check that it works. It is off until you turn it on in **Settings → General** (`playground_enabled`, or `SPARK_PULSE_PLAYGROUND_ENABLED=true`); with it off the page, its API and the **Try it** buttons do not exist.

Open **Playground** in the sidebar, or press **Try it** on a run. The picker lists runs that are ready (readiness was observed), each named by model, node and kind. With nothing running the page links to Recipes. Video and music runs are listed with a line saying they come later: they are long jobs.

## Check this model

One button, one small request for what the run serves, and a verdict in plain words:

- **It works.**
- **It answered, but it looks wrong**, with why: empty text, a vector of zeros or one that is not numbers, a picture that cannot be decoded, silent audio.
- **It failed**, with the engine's own error.

Time to first token, total time and tokens a second are shown where they exist. A figure that could not be measured is left out, never shown as 0. An MCP client has the same check as `check_model`.

## What each kind offers

| Kind | What you can do |
|---|---|
| Chat | Streamed answers, the model's thinking folded apart, Stop, Clear, a system prompt, max tokens, temperature, thinking off, a picture for models that read them. Under each answer: first token, tokens a second, tokens in and out. Enter sends, Shift+Enter starts a new line. |
| Embedding | One or two texts: dimensions, the first values, and how alike two texts are. |
| Decision | A state and typed questions (choice, yes or no, score), answered as bars. |
| Pictures | A prompt, size, steps and a seed (new each time unless you set one); the picture, with **Save**. |
| Speech | A text and a voice from the engine's own list; a player, with **Save**. |
| Transcription | A file, or the microphone where the browser allows it (only on https or localhost; on plain http the page says so); the text, with **Copy**. |

## What is kept

Nothing. A conversation, a picture or a recording lives in the page and is gone when you leave it. The server does not store it, write it to the event log or to its logs, and the page sends nothing to analytics.

## How a request goes

The browser names a run and never a host, a port or a path. The server resolves the run the way a benchmark does, checks it is ready and of the right kind, and sends to a path fixed in the code, with typed and bounded fields only. A chat stream passes through as it arrives, and when you press **Stop** or close the page the request to the engine is closed at once, so it stops generating. At most 8 playground requests run at once; the next one is told to wait (429).
