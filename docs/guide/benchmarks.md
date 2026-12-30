---
title: Benchmarks
description: Measure how fast a run is, read each figure on a result, and compare results across models, engines and settings.
---

A benchmark sends real requests to a live run and times them. Use it to answer how fast a model is on your hardware, how it behaves when several people ask at once, and whether a change made it faster or slower.

## Turn it on

The Benchmarks page is off by default. Open **Settings**, then **General**, switch on **Benchmarks** and save. It applies at once. (`SPARK_PULSE_BENCHMARKING_ENABLED=true` does the same from the environment, and then the switch is fixed.) With it off, `/benchmarking` goes to Overview.

A chat benchmark is driven by the `llama-benchy` tool, which is an optional extra. If it is missing, the launcher shows the command to install it into the control plane's own environment, and you restart the control plane afterwards:

```bash
uv tool install 'spark-pulse[benchmarking]'
```

Run it again with the extra and it replaces the installed tool in place. Every other kind of run is timed by the control plane itself and needs nothing more.

## Run one

A benchmark sends real requests to the run, and other people may be using it. They will see it slow down while it is measured. The run keeps serving.

1. Press **Benchmark** on a live run, or **New benchmark** on the Benchmarks page and pick a run.
2. For a chat run, choose what you want to know:

   | Preset | Question it answers | What it sends |
   |---|---|---|
   | **Quick check** | How fast is it for one person? | one user |
   | **Several users** | How does it hold up when several people ask at once? | 1, 2, 4 and 8 users |
   | **Long context** | How much slower does a long prompt make it? | a prompt after no context, then after 4K, 16K and 64K tokens of it, as far as the run's context limit allows |

   Long context is off when the recipe states no context limit. Each preset says roughly how long it takes when an earlier benchmark of the recipe allows an honest guess. The figure is a ceiling.

   **Advanced** edits the tool's own parameters: prompt sizes, reply sizes, context before the prompt, parallel users and runs for each test. Lists are comma-separated whole numbers.
3. Other kinds ask for what suits them:

   | Kind | The launcher asks for |
   |---|---|
   | Pictures, video | How many to make, size and steps. A clip takes minutes, so the default is one short clip. |
   | Embedding | Requests, texts per request, words per text. |
   | Speech | Phrases, a voice and a language. |
   | Transcription | Which recording (English or Russian), and which API. |
   | Music | Songs, length, style and lyrics, or instrumental. |
   | Decision | Which questions (English, Russian or both) and the batch size. |

   Empty fields take the defaults. For these kinds the first request is a warm-up and is not counted.

The benchmark appears at the top of the list with its progress. One that fails says why in its row. One that finished but measured nothing says so, and is never counted as a result.

## The list

One row per benchmark, newest first: the recipe, its kind, engine and node count, the result in words, how it moved from the previous benchmark, and when. For example, *51.8 tok/s for one user · first word in 0.18 s*, or *2.11 s a picture, 1024×1024*.

The change is against the previous benchmark of the same recipe, engine, nodes and settings. It reads *8% faster* in green or *8% slower* in red, whichever way the number moved. A move under 3 percent reads *about the same*. With nothing to compare against, the page says so.

**Search** finds a recipe, engine or model. A filter by kind appears once more than one kind was measured. **Latest per model** drops the repeats. The whole row opens that benchmark.

## Read a result

A benchmark's page opens with one sentence and up to four figures, each with what it means and which way is better. The headline is read at a stated condition, never as an average: one user, the shortest prompt measured.

| Figure | Means | Better |
|---|---|---|
| Speed for one user | Tokens a second it writes when one person is asking | Higher |
| Best total speed | The most tokens a second it writes for everyone together, with how many users it took | Higher |
| Reading speed | How fast it reads the prompt, in tokens a second | Higher |
| First word | Time until the first word of the answer appears | Lower |

Below them:

- **How it scales** (chat). Speed against parallel users, for all users together and for each. And the first word against prompt length. Total speed that stops rising shows where the engine is full. Each user's speed falling shows what sharing costs.
- **Every test** lists each combination it ran: users, prompt, reply, reading speed, speed, peak and first word.
- **What the node did.** Energy, GPU power, GPU busy, peak memory, memory added and time to start. They come from the node rank zero ran on, read about once a second. A node that could not be read leaves them out, and a GB10 has no GPU memory figure of its own. Energy is the GPU's alone. For chat it covers the whole benchmark. For other kinds it is per picture, clip, request or question.
- **Settings used**, and how tokens were counted: from the engine's token ids, the engine's usage count, a local tokenizer, or roughly one per chunk.
- **The change** against the previous benchmark, with a link to it.
- **Raw result**, the tool's own report as stored.

Other kinds read the same way with their own figures. Time for one, per minute and pixels a second for pictures and clips. Work for a second of sound, first sound and words wrong for speech and transcription. Texts a second for embeddings. Questions right, calibration error and batch times for decisions. A value under 1 for *work for a second of sound or clip* is faster than real time.

**Run again** repeats it with the same settings, while the run it measured is still serving. **Open the run** goes to the run. **Delete** removes the benchmark and its measurements and nothing else.

## Compare

Tick two or more rows, or choose **Compare with…** on a benchmark, to open the comparison. Columns are named by recipe and day, and by engine when the engines differ. The first is the base, and you can change it. Figures are grouped as speed, waiting, quality and node, with which way is better. A figure that is neither better nor worse, such as what the GPU drew, is not colored.

When the benchmarks asked for different things, the page lists what differed, because the figures are only like for like when the settings match. Benchmarks of different kinds cannot be compared, and a running, failed or empty one has nothing to compare.

## What the numbers are not

- A benchmark measures one run at one time on a node that may be doing other work. Run it twice before you trust a difference of a few percent.
- Speeds measured on a Spark may not carry over to other machines, and the other way round.
- The speed for one user at a short prompt is the best case. For capacity, read the several-users and long-context results.
