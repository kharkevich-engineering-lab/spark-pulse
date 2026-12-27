# The Playground

Try a running model from the app, and check that it works. It is off until you turn it on in **Settings → General** (`playground_enabled`, or `SPARK_PULSE_PLAYGROUND_ENABLED=true`); with it off the page, its API and the **Try it** buttons do not exist.

Open **Playground** in the sidebar, or press **Try it** on a run. The picker lists runs that are ready (readiness was observed), each named by model, node and kind. With nothing running the page links to Recipes. Video and music runs are listed with a line saying they come later: they are long jobs.

## Check this model

One button, one small request for what the run serves, and a verdict in plain words:

- **It works.** Where it only thought (no words inside the budget) or the answer was cut short, it says so; a speech model that only copies a voice is checked with the bundled sample, and says so.
- **It answered, but it looks wrong**, with why: empty text, a vector of zeros or one that is not numbers, a picture that cannot be decoded, silent audio.
- **It failed**, with the engine's own error.

Time to first token, total time and tokens a second are shown where they exist, with what came back beside them ("768 numbers", "512×512 picture", "1.5 s of sound"). An error inside a stream is a failure with the engine's words. A figure that could not be measured is left out, never shown as 0. An MCP client has the same check as `check_model`.

## What each kind offers

| Kind | What you can do |
|---|---|
| Chat | Streamed answers, the model's thinking folded apart, Stop, Clear, a picture for models that read them, and an **Options** fold (closed, saying how many differ from the default) with the system prompt, max tokens, temperature and thinking. Answers keep their line breaks and fenced code is drawn in a block with **Copy**; a stream that ends without its finish marker is shown as cut short. Under each answer: first token, tokens a second, tokens in and out. Enter sends, Shift+Enter starts a new line. |
| Embedding | One or two texts: dimensions, the first values, and how alike two texts are. |
| Decision | A situation and typed questions (choice, yes or no, score), answered as bars. |
| Pictures | A prompt, size, steps and a seed (new each time unless you set one); the picture, with **Save**. |
| Speech | A text and a voice from the engine's own list; a player, with **Save**. A model that only copies a voice asks for a recording and what it says, or the bundled sample. |
| Transcription | A file, or the microphone where the browser allows it (only on https or localhost; on plain http the page says so); the text, with **Copy**. |

## What is kept

Nothing. A conversation, a picture or a recording lives in the page and is gone when you leave it. The server does not store it, write it to the event log or to its logs, and the page sends nothing to analytics.

## How a request goes

The browser names a run and never a host, a port or a path. The server resolves the run the way a benchmark does, checks it is ready and of the right kind, and sends to a path fixed in the code, with typed and bounded fields only. A chat stream passes through as it arrives, and when you press **Stop** or close the page the request to the engine is closed at once, so it stops generating. At most 8 playground requests run at once; the next one is told to wait (429).

The server sends no key to the engine (the run's own key is redacted when stored, so it does not hold it); a run that asks for one answers 401 and the page says plainly that it needs an API key. What the engine answers is bounded while it is read (no compressed answers, a byte cap per kind, a size and time limit on a stream), a request is bounded before it is parsed (413 past its size; limits on messages, parts, text and pictures), and leaving the page, choosing another run or pressing Stop ends everything in flight, including the microphone.
