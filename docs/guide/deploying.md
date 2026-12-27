# Deploying a model

## The path a deploy takes

```mermaid
flowchart TD
  R["Recipe<br/>model + engine + args"] --> P["Plan<br/>resolve engine, image, model, mods, port"]
  P --> F{"Pre-flight<br/>per node"}
  F -->|blocked| X["Refused, with the reason<br/>and what to do about it"]
  F -->|"passes, or you skip it"| C["Create the record"]
  C --> W["Pull the image, copy the model<br/>to each node that lacks them"]
  W --> G["Start every rank<br/>through its node's agent"]
  G --> S["Running<br/>· ranks · metrics · log"]
```

**Plan** resolves everything up front — which engine, which image at which digest, which model, which mods, which port — and starts nothing. It is what the Deploy preview shows you, and it is the same call the API exposes as `POST /api/deployments/plan`.

**Kubernetes** is a second reading of the same plan, offered under the preview and never applied. *Render manifests* turns the run into what a cluster would be given: a `Deployment` for one rank, a `LeaderWorkerSet` for a vLLM or SGLang run across several, a `Service` in front of the API port, and the Hugging Face cache as a `PersistentVolumeClaim` or a host path (the choice beside the button, or `kubernetes.hf_cache` in `settings.json`; `hf_cache_claim`, `hf_cache_path`, `hf_token_secret` and `namespace` sit beside it). The token is a reference to a Secret, never its value. Under the YAML are the **findings**: what the manifests needed that the run's description does not carry — how many GPUs a rank uses, where the model file is, the engine's user, ulimits, mods — each said rather than guessed. The same call is `POST /api/deployments/plan/kubernetes`. A run that spans nodes over llama.cpp's RPC backend is refused there: the head needs each worker's address, and nothing in the plan names one a pod would have.

**Pre-flight** then asks each node the questions a deploy would otherwise discover the hard way: is Docker there, is the image there, is the port free, is there disk, is there memory. A *blocked* verdict refuses the create — every condition it blocks on is one the deploy would hit anyway, minutes later, with a container already pulled and a worse error. **Deploy anyway** (`skip_preflight` in the API) is there for when you have judged the report wrong.

A pre-flight is honest about the difference between a wait and a failure: an image that is not on a node yet is a **delay**, not a block, and the report says how many bytes have to move first. A model the control node holds and another node of the run lacks is the same kind of delay, and the report says the deploy copies it.

**What a node lacks is fetched before anything starts.** The engine image is pulled on each node that does not have it, and then the model, and any repository the recipe's `downloads` names, is copied from the control node to each node of the run without a verified copy ([replication](models.md#replicating-to-other-nodes)). Both happen in the background: the create returns at once, the run reads *Pulling*, and its timeline names what is moving. Only then are the ranks created. If the copy fails the run ends in *error* with the repository, the node and the reason, and no rank was started.

## Ports

A recipe's port is a **preference**. If a node the run will occupy already holds it — a run on record there, or a listener the node itself reports through its agent — the plan moves the run to the first free port in `default_port_range_start`…`_end` and says who held it (*port 8000 is held by run qwen; this run gets 9000*). That is how two runs share a node. A node that cannot be asked is not assumed free: the plan judges it by the records alone, says so, and the pre-flight asks again before anything starts.

A port you type in **Deploy options** (or send as `params.port`) is a **pin**: kept exactly as given, and blocked by the pre-flight if it is taken. Leave the field empty to take the recipe's preference.

Readiness is checked against *this* run's server. Where the engine's readiness path is its model listing (vLLM's `/v1/models`), a 200 has to name the run's served model — `--served-model-name` if the command sets one, else the model as the command hands it to the engine. A 200 naming another model is somebody else on that port: the deploy keeps waiting, and if the deadline passes the error says which model answered.

## Sharing a node

A port is the first thing two runs on one node collide on; memory is the second. `gpu_memory_utilization` (SGLang's `--mem-fraction-static`) is a fraction of the node's **total** memory — on a GB10, the 121 GiB unified pool — and the engine takes all of it at startup. vLLM checks that fraction against what is *free* and refuses with *"Free memory on device … is less than desired GPU memory utilization"*, but only after the image is pulled and the container started.

So the plan does the arithmetic first. For each node the run occupies, it lists the runs already there — live ones, and a stopped one whose containers were never confirmed gone — and what each claims:

- a run whose engine takes a fraction claims that fraction of the node's total;
- a run whose engine allocates as it goes (llama.cpp) claims what the node, asked through its agent, says its containers hold;
- a run counts at the **largest** of what its fraction entitles it to, what the node measures it holding, and what a run of the same recipe and settings was seen holding before (below) — SGLang's static fraction leaves out its CUDA graphs and its heap, and llama.cpp grows its cache under load;
- a run whose claim cannot be read — the node did not answer, or reports no memory for it — is **unknown**, never zero.

What is left is the total, less those claims, less 4 GiB for the host itself (the kernel, Docker, the agent: memory no run's fraction may count on) — and never more than what the node says is free right now, less 2 GiB when somebody else is on it, because that figure moves by a couple of gigabytes from one minute to the next. The free figure is what catches memory no run of ours holds: a download, a container somebody started by hand, the desktop. A run that asks for more is **blocked** — *run qwen holds 0.80 (96.9 GiB); at most 0.16 is left and this run asks 0.50* — and an unknown co-tenant turns the check into a warning instead, since the budget has a hole in it. Alone on its node, a run is blocked only when the node's free memory is short of its claim, which is the engine's own check run early.

**GPU memory** in Deploy options sets the fraction (empty takes the recipe's). A recipe that serves pictures, video, speech or music has no such field, and no parallelism fields either: those engines map no fraction and have no rank layout, so the form shows the port and the extra arguments and sends nothing else. After a preview, every node gets a bar — each run on it, the host reserve, memory held outside any run, this run's claim and what is free — and a node somebody else is on gets one line — *Shares spark-a with qwen (0.80). Up to 0.16 fits.* — with a button that takes that value when the run does not fit. The plan carries the same figures as `memory_budget`, one entry per node.

### Does the model fit inside its fraction?

An engine that maps no fraction has no claim to read before it has run: an image or video server (SGLang Diffusion, vLLM-Omni) loads what the model needs and says nothing in advance, and the size of the weights on disk does not predict it (a repository holds variants and encoders the engine never loads, and 32-bit files are loaded as 16-bit: measured footprints ran from a third of the bytes on disk to a little over all of them). So the recipe may say it: `engines.<name>.memory_gib` is what a run on that engine takes from a node while it serves, in GiB, and it is the run's claim from the first plan (`claim_source: recipe`), so a run that cannot fit is refused before the pull. It is per engine because two engines hold very different amounts for the same model, and it is what the **node** loses, not only what the GPU process reports: an engine that keeps the weights in host memory shows a few GiB on the GPU while the unified pool loses ten times that.

```yaml
engines:
  sglang-diffusion:
    args: --served-model-name Wan-AI/Wan2.2-T2V-A14B-Diffusers
    memory_gib: 90
```

The footprint sampler still records what each run held, and a plan carries the larger of the two (`claim_source: observed` when the measurement is the larger): a measurement can raise the recipe's figure and never lowers it. Without the field a **first** run is not judged, and every later plan of the same thing is held to what that run was seen holding. The figure is not part of what a run is: writing it into a recipe does not change the run's `intent_hash`, so footprints measured before still belong to it. An engine that takes a memory fraction ignores it. The refusal says where its figure came from, and does not suggest a fraction, a context length or a batch the engine does not have.

The recipe list's fit reads the same figure. Without it a recipe is sized by the weight files in its repository plus the engine's overhead, which for a picture or clip model counts encoders and duplicates the engine never loads, and called models *won't run* that were running; with it, the figure for the engine the recipe defaults to is the need, a node's worth of it, with nothing added. A request that names no parameters is judged the same way: the figure is read off the recipe, not off the request, where a measured footprint is found only by a request with the same intent — the same port, nodes and overrides.

Fitting beside the others is half the question; the model then has to fit in the fraction it was given. vLLM sizes its KV cache from what is left of the fraction after the weights and refuses — *no available memory for the cache blocks* — after the load. The pre-flight's **GPU memory** line estimates weights (measured from the snapshot on the node) plus the KV cache at the run's context, and when that is more than the fraction it says by how much and offers the two ways down: the smallest fraction that holds it (a one-click value in the preview, when that much is left beside the others) and the longest context that fits in the fraction as given.

### Checked again at the launch

The plan is judged before the image pull, and on a Spark the pull fills the unified pool with page cache. So after the pull, before any container is made, each node is asked again whether this run's claim is free — less whatever runs still starting there have claimed and not yet mapped. Short of it, the page cache is dropped (on a node another run is serving on, only that: compaction would stall it), and the launch waits up to `memory.launch_wait_seconds` (90 by default) for the memory to come — a run beside one that is stopping gets it a moment later. If it does not, the run fails before anything was started, with the numbers and who holds them:

> not enough free memory on spark-a to start the engine: it asks 0.12 of 121.6 GiB (14.6 GiB) and 11.2 GiB is free after waiting 90s (run inkling holds 85.6 GiB; 21.4 GiB is held outside any run). To start it, lower gpu_memory_utilization to 0.09 or less, or stop a run on this node

A node that cannot be asked is let through with an event saying so — the engine's own check is still there. Settings → Memory turns the check off (`memory.check_before_launch`) or changes the wait. The control node can drop its caches only when the `spark-pulse` service unit lets its agent use sudo; a unit written before this release carried `NoNewPrivileges`, and an event says to reinstall it (`spark-pulse install`, `--user` for a user service).

### What a run was seen holding

Every minute, each node a ready run is on is asked what that run's containers hold, and the largest figure is kept against the run's intent hash — what the run *is*, whatever it was called — and the node's size in whole GiB. The next plan of the same thing on a node of that size counts at least that much, for itself and as a co-tenant: an estimate is replaced by a measurement once there is one. The figure only rises.

When an engine fails before it is ready, its error keeps the exception lines from above the last 20 log lines under *Root cause:* — vLLM's last lines are its API server's wrapper traceback, and the line that says why is further up, in a container that may have been removed by the time anybody looks.

## Deploying a model that is not downloaded

The create is not refused. It comes back with a structured `detail.missing_model`, which the UI turns into an offer, **Download and deploy**:

```mermaid
sequenceDiagram
  participant U as You
  participant CP as Control plane
  participant HF as Hugging Face
  U->>CP: deploy this recipe
  CP-->>U: the model is not here — download it?
  U->>CP: yes
  CP->>HF: download (tracked job, with progress)
  HF-->>CP: done
  CP->>CP: start the deployment that was waiting
```

The waiting deployment is recorded, so a restart in the middle of a 26 GB download does not lose it: reconciliation at startup settles anything the completion hook could not. Where the download runs follows **Download on** ([models](models.md#downloading)); with it on *Automatic*, a multi-node run the control node cannot serve downloads on each of its nodes that lacks the model.

### Other repositories a run needs

Some engines read files from a second repository beside the model: the original checkpoint's last shards next to a quantised pack, for example. A v2 recipe names them with a top-level `downloads:`, whatever its engine:

```yaml
recipe_version: "2"
name: DeepSeek V4.1 Flash, quantised
model: example-org/DeepSeek-V4.1-Flash-quantised
downloads:
  - repo: deepseek-ai/DeepSeek-V4.1-Flash-1214
    patterns:
      - model-00047-of-00048.safetensors
      - model-00048-of-00048.safetensors
```

`repo` is the repository id, `owner/name`. `patterns` says which of its files, as globs; without it, or with an empty list, the whole repository is taken.

A deploy holds each of these to the rule the model is held to: present when the control plane's catalogue has it, or when every node of the run does. If one is missing the create comes back with the same `detail.missing_model`, naming that repository, and **Download and deploy** fetches everything that is missing: the model if it is not here, and each missing repository narrowed to its patterns. The deployment waits for all of the downloads; if one fails or is cancelled, nothing is deployed and the record says why. The plan lists them as `downloads`, each with `present` and the nodes that lack it, while `model_present` stays the model's own answer.

The control plane only puts the files on the nodes. A repository the control node holds is copied to each node of the run that lacks it when the run is deployed, as the model is. They land in the Hugging Face cache, which every engine container already mounts, and the engine finds them there by repository id as it finds the model. A recipe's disk size on the Recipes page counts them.

### Files a run stops reading after its first start

**`keep_after_start` deletes files of the model, once you allow it.** Nothing is deleted until *Delete files a run no longer reads* is turned on (below). With it on, a v2 recipe that carries the key has every file of its `model` that matches none of the listed patterns deleted from the run's nodes and from the control node, once a run of the recipe has become ready. If the engine ever needs those files again, the whole model has to be downloaded again.

It is for an engine that reads the model's large files only once: at a node's first start it writes a weight file of its own from them, into its own cache, and from then on opens only the small files and perhaps one shard. The rest of the pack would otherwise sit unused on every node.

```yaml
recipe_version: "2"
name: DeepSeek V4.1 Flash, quantised
model: example-org/DeepSeek-V4.1-Flash-quantised
keep_after_start:
  - "*.json"
  - "*.jinja"
  - model-00043-of-00043.safetensors
```

The patterns are globs over the model's file names, the same as a download's `allow_patterns`. The list has at least one pattern; leave the key out to keep everything. It applies to `model` only, never to a repository under `downloads`, and not at all when a deploy names another model than the recipe's.

**When.** After the run has answered its readiness check, in the background. A run that fails, is stopped before it is ready or never answers deletes nothing. The run does not wait for it and cannot be failed by it: a deletion that is refused or goes wrong is a warning on the run's timeline (`model.narrow.skipped`) and on the run, and the run keeps serving.

**What is deleted.** For the revision the control node's copy is at (`refs/main`), the files outside the patterns are removed from the control node's copy and from the copy on each other node of the run that loads the model. A node's own agent does it there: it is told exactly which files to keep, records the patterns first, removes the other files of that revision and then the bytes no revision of the model on that node still uses. A file whose bytes another revision still uses keeps them, a file the model's manifest does not list is left where it is, and nothing is copied. The run's timeline says when each copy starts and how much it freed (`model.narrow.started`, `model.narrow.completed`). Each copy then records the patterns the way a filtered download does, so the Models page reads *verified* and the next deploy starts at once with nothing to copy and nothing to delete.

A model that is only on the nodes (downloaded there, with no copy on the control node) is narrowed there too, by the file list the control plane kept when it was downloaded.

**Said before it happens.** The deploy preview and the run carry a warning that names the model and the patterns and, when the size is known, about how much each copy gives back. It stops appearing once the control node's copy is narrowed.

**Turning it on.** *Delete files a run no longer reads* on the Models page's Sources section (`models.narrow_after_start`) is off by default, because a recipe can come from a collection that updates itself and the recipe alone should not decide what is deleted. Off, nothing is deleted whatever a recipe says, and a run is told nothing about it; the plan still lists the recipe's `keep_after_start`.

**What stops it.** Each of these leaves the copy as it is and says so in a warning on the run:

- the patterns match no file of the model (a typo would otherwise delete all of it);
- the copy does not verify, or was downloaded with a filter that already lacks a file the patterns keep;
- another deployment that is not stopped reads the same repository, as its model or as a repository its recipe's `downloads` or arguments name, or does not say which model it uses: the model is narrowed after a start that finds no other run of it;
- a download of the model is running;
- the control node holds a copy that could not be narrowed: the nodes are then left alone too, because their copies are judged by that one;
- a node's agent is older than this control plane: update the agent (Nodes, then Update agent) and the next start narrows that node's copy. The other nodes are narrowed meanwhile;
- a node cannot be asked, or holds the model with no file list kept for it here;
- this control plane is not the leader.

**Cut short.** A node's agent records the patterns before it removes the first file, so a deletion stopped half way (a crash, a restart) leaves the patterns recorded over files that are still there. The next ready run finds those files and finishes the job.

**Other runs of the model.** A run of the same model that starts while its files are being deleted waits until the deletion is done. Once the control node's copy has been cut down, a run of a recipe that keeps different files, or all of them, is refused before it starts, and the deploy preview says so: it would otherwise start on files that are gone. Download the model again to deploy it that way.

**Getting the whole model back.** Remove `keep_after_start` from the recipe first, or the next ready run deletes the files again. Then download the model again on the Models page, without patterns: the copy on the control node is whole again and no longer filtered, and the next deploy copies the whole model to each node of the run.

## One machine or several

The same form. A recipe declares what it needs, and **Deploy options** lists the nodes that take runs: a node set not [schedulable](nodes.md#schedulable) is not offered, and when the control node is one of those the lowest-id peers are picked for you. If you name several nodes, the deployment is a gang of ranks — one container per rank, each started through its own node's agent, all carrying the same generation so a half-started attempt can be told from a running one.

## What a recipe serves

A v2 recipe can say what kind of endpoint it starts with a top-level `serves:` — `chat`, `embedding`, `image`, `video`, `speech`, `transcription`, `music` or `decision`. Absent means `chat`, so every recipe written before the field existed is unchanged.

```yaml
recipe_version: "2"
name: Qwen3-Embedding-4B
model: Qwen/Qwen3-Embedding-4B
serves: embedding
engine: vllm
engines:
  vllm: {}
```

- **vLLM** renders `--runner pooling` for `embedding`, unless the recipe's own args (or the deploy's extra args) already name a `--runner`.
- **An engine whose spec claims `image`** serves pictures through the OpenAI images API (`POST /v1/images/generations`, and `/v1/images/edits` where the model edits). Two in the default index do: `vllm-omni` and `sglang-diffusion`, both the publishers' own images, one node each. A recipe names one Hugging Face repository in diffusers layout as its `model`, exactly as a chat recipe names its checkpoint; nothing about the launch is added for the kind, because the engine's spec is the whole command.
- **The same two engines serve `video`**, with the same launch. What differs is the request: a clip is three calls, not one. `POST /v1/videos` (a multipart form: `model`, `prompt`, `size`, `seconds`, and an `input_reference` file to start from a picture) answers a job; `GET /v1/videos/{id}` is polled until its `status` is `completed`; `GET /v1/videos/{id}/content` is the mp4. A clip takes minutes, and what to ask a given model for — size, frames, frame rate, steps — is in its recipe's notes, since a recipe cannot change a request.
- **`speech` and `music` run on an engine whose spec claims them**: `vllm-omni` (Qwen3-TTS, VoxCPM2, MiniMax Music 3), answering `POST /v1/audio/speech`, and `ace-step` (ACE-Step 1.5), which serves music only and over its own API of jobs. **`transcription` runs on vLLM**, which answers `POST /v1/audio/transcriptions` for Whisper and Qwen3-ASR on its default runner, so nothing is rendered for the kind; a recogniser takes a memory fraction and a context length like any model on vLLM, and the deploy form shows them.
- **`decision` is a System 1 model**: a state (text or JSON) and typed questions in — `choice` among named options, `noul` (how likely a statement is true), `score` (where it sits on an ordered scale) — and probabilities out, in one forward pass, with no text generated. Both engines answer the same Jev-shaped `POST /v1/systemone`: `sglang/clef` (Cloudflare's Clef checkpoints on the stock SGLang 1.0 image; a recipe names it as `engine: sglang/clef`, and the deploy form keeps the context length and memory fraction, which SGLang reads) and `laya` (Laya's server, whose recipe names the repository `convaiinnovations/laya`; a request's `model` picks the checkpoint — `english`, `multilingual`, `typed-decisions` — or lets the server route by language). How well a model's probabilities are calibrated is the server's business: Laya's applies its authors' temperatures, Clef comes calibrated, and a recipe has no field for it, since Spark Pulse does not stand between a client and the model.
- **A server built of stages says what each takes.** vLLM-Omni's speech and music servers are two stages, each taking 0.3 of the device unless told otherwise — about 72 GB for a 1.7B voice model. `engines.vllm-omni.stages` lists the stages in order, each with the settings vLLM-Omni accepts for one stage; Spark Pulse renders them as `--stage-overrides` with each stage under its index, and an empty stage keeps the server's own settings. Each `gpu_memory_utilization` is a share of the whole device, and together they may not pass 1. When every stage names one and the recipe writes no `memory_gib`, their sum is the run's claim (`claim_source: fraction`); a written `memory_gib` is a measurement and wins. Unlike `memory_gib`, the stages are part of what the run is — they change its command line — so they change its `intent_hash`. Only `vllm-omni` takes the field, and a recipe that also writes `--stage-overrides` in `args` is refused rather than left to guess which one counts.

```yaml
serves: speech
engine: vllm-omni
engines:
  vllm-omni:
    args: --served-model-name Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice
    stages:
      - gpu_memory_utilization: 0.08
      - gpu_memory_utilization: 0.08
    memory_gib: 16
```

- **Every other engine** refuses a kind it does not claim, at plan time and in the recipe's engine table, with the reason. SGLang's `--is-embedding` and `llama-server`'s `--embedding` exist, but nothing here has launched them; a refusal is cheaper than a run that starts and answers the wrong API.
- **The run keeps it.** The deployment record carries `serves` from the moment it is planned, so editing or uninstalling the recipe later does not change what an existing run says it is. A record without the field is `chat`.
- **A benchmark measures what the run serves.** A chat run is driven by llama-benchy, with the prompt sizes, reply sizes, context depths and parallel users the launcher sent. On SGLang the tool is told not to ask for token ids (`--extra-body return_token_ids=false`), which SGLang refuses with a 400, and counts tokens from the stream's usage instead (`token_counting` in the result says how). A benchmark in which every request failed ends as an error that carries the engine's own reason, not as a completed one with empty figures. A GGUF repository with no tokenizer in it is measured with the tokenizer of the base model it names. A run that serves pictures or clips is timed by the control plane over the run's own API: how many seconds one takes at stated settings. By default three pictures at 1024x1024 after a warm-up that is not counted, or one three-second clip with no warm-up, because a clip takes minutes; `params` may name `requests`, `size`, `steps`, `guidance_scale`, `warmup`, `prompt` and `timeout`, and for a clip `seconds`, or `num_frames` with `fps` (which say a length the same way on both engines). The result carries `seconds_per_item`, `seconds_min`, `seconds_max`, `items_per_minute` and what was asked, and no token figures. Steps are left to the server unless named: the right count is the model's, and the recipe's notes say what it is. A run that serves embeddings is timed the same way, over `/v1/embeddings`: by default at least twenty requests of sixteen texts of about 128 words each, one after another, after a warm-up that is not counted, and for at least ten seconds (`min_seconds`; twenty requests alone are over in a second on a small model, before the node has been read twice; never more than a thousand requests); `params` may name `requests`, `min_seconds`, `batch_size`, `words`, `warmup` and `timeout`. Its result carries `requests_per_second`, `texts_per_second`, `seconds_per_request`, `seconds_min`, `seconds_max`, the counts (`requests`, `texts`, `tokens`), the vector's `dimensions`, and `tokens_per_second` when the server's answers count tokens (it is not guessed when they do not). A run that serves speech is timed over `POST /v1/audio/speech`: by default eight phrases, an English and a Russian one in turn, as WAV, after a warm-up that is not counted, in the first voice the server lists (`GET /v1/audio/voices`) when none is named (a model that only copies a voice, such as Qwen3-TTS Base, refuses a named voice; it is then sent the packaged English recording, or the Russian one when `language` is Russian, as `ref_audio` with its transcript as `ref_text` and `task_type: Base`, and the result's `settings` say so), and one more request in the streaming form to time the first sound; `params` may name `requests`, `text`, `voice`, `language`, `response_format`, `stream`, `warmup` and `timeout`. The length of each answer is read off its WAV header, and the result carries `audio_seconds` (the mean length of what was spoken), `compute_seconds_per_audio_second`, `first_audio_seconds` (null without `stream`, or when the server would not stream, with `stream_error` saying why) and `sample_rate`. A run that transcribes is handed one of two recordings the package carries, from the FLEURS test set (CC BY 4.0, attributed in `spark_pulse/data/bench-audio/references.json`): English, 10.8 s, or Russian, 11.5 s, chosen by `language` (`en` by default); by default ten transcriptions after a warm-up, and more until ten seconds have passed (`min_seconds`, as for embeddings; ten clips are over in a second and a half on Whisper turbo, before the node has been read three times; never more than a thousand requests). `api: auto` asks `POST /v1/audio/transcriptions` and, when the engine answers 400, 404 or 405, a chat completion carrying the audio as an `audio_url` — how a recogniser served as a chat model (Nemotron 3.5 Transcribe) answers; `api` may also name `transcriptions` or `chat`; `params` may name `requests`, `min_seconds`, `language`, `api`, `warmup` and `timeout`. What was heard is scored against what was said: `word_error_rate` is word edits over the reference's words after case and punctuation are dropped. The result carries `audio_seconds`, `compute_seconds_per_audio_second`, `word_error_rate` and `api`, the way that answered. A run that makes music is asked for songs: by default one of 30 seconds with a verse and a chorus in a stated style; `params` may name `requests`, `seconds`, `prompt` (the style), `lyrics` (`""` for an instrumental), `warmup` and `timeout`. On vLLM-Omni (MiniMax Music 3) a song is `POST /v1/audio/speech` with the lyrics as `input`, the style as `instructions` and the length as `max_new_tokens` (audio frames, 25 a second); on ACE-Step it is a job at the server's root (`POST /release_task`, polled with `POST /query_result`, then the file it names), and its first song, which loads the models, is a warm-up by default. Neither makes exactly the length asked for, so `audio_seconds` is the length of what came back, read off its WAV, and the result names the `api` (`speech` or `task`). A decision run is asked every typed question the package carries (`spark_pulse/data/bench-decision/questions.jsonl`: 160 written for Spark Pulse, MIT, English and Russian, a third each of choices, statements and scores, statements written as claims rather than questions — a model that reads "Is it positive?" as a statement answers no to everything), one a request; `language` (`all`, `en` or `ru`) picks which. A temperature for each kind of question is fitted on the 40 rows marked `dev` and applied to the 120 marked `test`, which are the ones scored, so the result says both how calibrated the raw probabilities were and how calibrated they could be, without changing the run. Then batches of `batch_size` questions (10 by default, at most 32) about one state are timed, at least `latency_requests` of them (20) and for at least `min_seconds` (10); `params` may also name `warmup` and `timeout`. The result carries `questions_scored`, `questions_dev`, `accuracy` and `accuracy_choice`, `accuracy_noul`, `accuracy_score`; `brier` and `ece` (top-label, ten equal bins) with `brier_calibrated` and `ece_calibrated`; the fitted `temperatures` by kind; `question_seconds_p50` and `_p95` for one question a request, `batch_seconds_p50` and `_p95` for a batch, `batch_size`; and `api: systemone`. `seconds_per_item` is a question's median, and the energy is per question. `POST /api/benchmarks` answers 409 for a kind no driver measures — today only a kind this build does not know — in words that name the kind and list the kinds that can be measured, and the run row does not offer the button for it.
- **A benchmark also records what the node did meanwhile.** Whatever the kind, the node rank zero is on is read through its agent about once a second while the benchmark runs, and the result carries `node_memory_peak_gb` (total less available — on a GB10 the pool is unified and this is the memory figure), `node_memory_rise_gb` over a reading taken before the first request, `gpu_utilization_mean` and `gpu_utilization_peak`, `gpu_power_mean_w`, and `gpu_memory_peak_gb` where a card reports GPU memory (a GB10 does not, and the key is null). `gpu_energy_wh_per_item` is the GPU's energy alone, not the node's: mean power over each measured request times its duration, for one picture, clip or embedding request; a chat benchmark's item is the whole run, because llama-benchy reports rates and not a count of generated tokens — `gpu_energy_item` says which. `ready_seconds` is how long the run took from start to answering, copied off its record. A node that could not be read leaves these null, never zero; `host_samples` says how many readings there were, and under three of them how busy the GPU was, what it drew and the energy are null too (one reading of a benchmark that lasted a second is the moment before the work), while memory, a level, stands. The result names the run's `engine`. Pictures add `megapixels_per_second` and, when steps were sent, `seconds_per_step`; clips add `clip_seconds`, `clip_frames`, `compute_seconds_per_clip_second` and `frames_per_second`, and `clip_size`: the frame size, the frames and the length are read off the clip file the engine returned (its MP4 headers), then off the finished job, then off what was asked — a clip asked for in seconds says nothing else about what was made, and three seconds asked of LTX-2.5 came back as 65 frames. What none of them says is null; steps left to the server stay unknown. The Benchmarks page says each result in its own words, with a row for each benchmark and its engine (`GET /api/benchmarks/latest-by-recipe` keys the newest benchmark that measured something, by recipe id, and another engine's newest by `<recipe id>@<engine>`), and a comparison of benchmarks of different kinds is refused (409) rather than setting seconds beside tokens.
- **Adding a benchmark for another kind** is one function and one table row. In `spark_pulse/tools/benchmarking.py`, write `_run_<kind>(record, params) -> dict`: read the run with `tools.deploy_dispatch.get_deployment(record["deployment_id"])`, ask its own API at `readiness.api_host_of(deployment)`, and return the result dict with `tool`, `kind`, `model` and the figures, raising a sentence an operator can act on when the engine refuses. Add the row to `DRIVERS`, which is all the routing there is: the router's 409, the MCP tool and the refusal text read it. Then give `spark_pulse/mock/benchmarking.py` canned results in the same shape, add the kind to `benchmarkKind` in `web/src/lib/utils.ts` with its fields in `BenchmarkLauncher`, declare its figures once in `METRICS` in `spark_pulse/tools/benchmark_figures.py` (unit, which way is better, group) and say them in `benchmarking.metric.*` and `benchmarking.say.*`. A driver should measure something an operator can check by hand against the engine, and say in its result what it asked for.
- **The curl a run offers asks for what it serves**: a chat completion, an embedding, one picture written to `image.png`, or one clip written to `video.mp4` — for video a single line that creates the job, polls it and fetches the result. A speech run is asked to say one sentence into `speech.wav`, in the first voice it lists (`GET /v1/audio/voices`) when it lists any, since a model of named speakers refuses a request that names none; a transcription run is sent that `speech.wav` and prints the text, so the two make a round trip (a recogniser served as a chat model, such as Nemotron 3.5 Transcribe, answers its chat API instead). A music run on vLLM-Omni gets two lines of lyrics as `input` and a style as `instructions` and writes `song.wav`; on ACE-Step, whose routes are at the server's root rather than under `/v1`, the line releases a 30-second song job (`POST /release_task`), polls `POST /query_result` until it ends and fetches the file it names. A decision run is asked two typed questions about one support message — which team should answer it (`choice`) and whether the customer wants money back (`noul`) — in the page's language, and the answer's probabilities are picked out with jq.
- **v1 serves chat.** Its `command` is a verbatim `vllm serve` line nothing rewrites, so a v1 recipe that claims another kind fails validation; declare it in v2.

A `speech`, `transcription`, `music` or `decision` recipe is refused at plan time on any engine but the ones above, as an `image` or `video` recipe is — `sglang/default` refuses a decision recipe; `sglang/clef` takes it. All four have benchmark drivers (above). What an image or video run does not have yet: a memory claim before its first run (the engine has no fraction flag, so the budget learns the footprint by measuring it) and a benchmark. Its metrics panel shows requests running, queued and finished: these engines count no tokens. On vLLM-Omni "running" counts the jobs it has accepted, so several video jobs sent together read as several running while one is. The published schemas are in `spark_pulse/schemas/`.

## Stopping and removing

Both are the same button in different states, and they are different operations:

- **Stop** ends the containers and keeps the record. A finished run is history you read: which ports it held, which ranks came up, why it ended.
- **Remove** clears the record. That is a second, separate decision.

Either way the request returns as soon as the intent is recorded: the badge reads *Stopping…* or *Deleting* while the reconciler makes it true, and the actions stay shut until it has. See [reconciliation](../architecture/reconciliation.md) for why it works that way.

## Mods

A recipe can name mods — a `run.sh` plus assets, applied inside the container before the engine starts. They are copied into each rank's container at deploy time through that rank's node service. Mods are validated before they run: a `run.sh` that would `rm -rf /`, `mkfs`, reboot or shut down the machine is refused, and one that reaches the network is flagged, or refused when `mod.network_policy` is `deny` (see [configuration](../reference/configuration.md)). A mod is found only in your own `custom-mods` directory, by a plain name. The deploy preview lists the container's environment variable names (a credential's value is never shown), its mounts and its mods.
