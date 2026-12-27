---
title: Engine metrics
description: What Spark Pulse reads from a running engine's Prometheus endpoint, what it keeps and what it leaves out.
---

Spark Pulse reads each running deployment's engine from the engine's own
Prometheus endpoint and keeps a short window of it in memory. This page says
what that window contains, what it deliberately does not contain, and where to
go when a short window is not enough.

Why it was built this way is the design record [Health history](design/health-history.md).

## What is collected

A background sampler (`spark_pulse/tools/engine_metrics.py`), started by the
app's `lifespan` and stopped on shutdown, sweeps every **running** deployment
every **5 seconds**. For each one it derives the metrics URL from the record —
the head rank runs on its node's host network, so it is the same address the
readiness probe already uses: `127.0.0.1:{port}` when rank zero is on the
control node, `<node address>:{port}` when it is on a peer — fetches the Prometheus text body, and
appends one reading to a `collections.deque` holding **720 readings**: one hour
per deployment, tens of kilobytes.

Each reading carries only what the engine published directly, plus rates
differenced from its counters:

A name in the table is the metric the engine publishes; *then* means the second is read only when the first is absent (an image from before the first existed). A list of candidates is never added together.

<!-- generated:engine-metrics -->
| Reading field | vLLM | SGLang | llama.cpp | SGLang Diffusion | vLLM-Omni |
|---|---|---|---|---|---|
| `running` | `vllm:num_requests_running` | `sglang:num_running_reqs` | `llamacpp:requests_processing` | `sglang:diffusion_num_running_reqs` | `vllm_omni:num_requests_running` |
| `waiting` | `vllm:num_requests_waiting` | `sglang:num_queue_reqs` | `llamacpp:requests_deferred` | `sglang:diffusion_num_queue_reqs` | `vllm_omni:num_requests_waiting` |
| `kv_fraction` | `vllm:kv_cache_usage_perc` then `vllm:gpu_cache_usage_perc` | `sglang:token_usage` | none | none | none |
| `prompt_tokens_total` | `vllm:prompt_tokens_total` | `sglang:realtime_tokens_total{mode="prefill_compute"}` + `sglang:realtime_tokens_total{mode="prefill_cache"}` then `sglang:prompt_tokens_total` | `llamacpp:prompt_tokens_total` | none | none |
| `generation_tokens_total` | `vllm:generation_tokens_total` | `sglang:realtime_tokens_total{mode="decode"}` then `sglang:generation_tokens_total` | `llamacpp:tokens_predicted_total` | none | none |
| `preemptions_total` | `vllm:num_preemptions_total` | `sglang:num_retracted_reqs` | none | none | none |
| `completed_total` | `vllm:request_success_total` | `sglang:num_requests_total` | none | `sglang:diffusion_requests_total` | `vllm_omni:requests_success_total` |
<!-- /generated:engine-metrics -->

SGLang's `prompt_tokens_total` and `generation_tokens_total` move only when a
request *finishes*. Read off a running engine, a 900-token answer that took 20
seconds was 0 tokens a second throughout and then all 900 in one interval.
`realtime_tokens_total` moves while the tokens are made, so it is read first.

llama-server publishes no KV-usage gauge and does not preempt, so two of the
six have no name to map. They stay `None` rather than being read off a metric
that means something else, and the panel shows a gap. The other engines added
alongside it publish either nothing (TensorRT-LLM's `/metrics` is JSON
iteration stats, not Prometheus text) or names nobody here has read off a
running instance, so they have no map: an unknown engine is tried against
every map in turn, and a body in one of these dialects still charts.

The two image and video engines count requests rather than tokens, so only `running`, `waiting` and `completed_total` have names for them (columns above).

`completed_total` is requests finished since the engine started: for SGLang
Diffusion every status, without the warm-up request the server sends itself
at start (the series labelled `is_warmup="true"`), so a run nobody has used
reads 0; for vLLM-Omni every finish reason, aborts among them. `running` does
not mean the same on both. SGLang Diffusion's is requests dispatched and not
completed. vLLM-Omni's is every request it has accepted and not finished:
four video jobs sent together read 4 while one is being made, and nothing it
publishes at v0.34.0 counts the one executing, so the figure is passed on and
the panel's hint says so. The names were read from the sources of
SGLang v1.0.0 (`multimodal_gen/runtime/observability/metrics.py`) and
vLLM-Omni v0.34.0 (`vllm_omni/metrics/`), not off a running instance. Nothing
else is mapped: both publish latency only as histograms, vLLM-Omni's token
counters are left alone because it is launched here for pictures, and there
is no KV cache or preemption to report. For such a run the panel shows
running, queued and finished, and leaves out the figures it could never
fill.

The audio kinds are read the same way, by engine:

- **Speech and music on vLLM-Omni** are the same server launched for another
  model class, and are tried against the vLLM-Omni map above first: requests
  running, waiting and finished. Nobody here has read `/metrics` off a running
  speech or music instance yet, so whether those names are all it publishes
  for them is not known; an unknown dialect is still tried against every map.
- **Transcription on vLLM** is vLLM, and its panel is a language model's:
  the prompt tokens a recording becomes, the generated tokens of its text,
  the KV cache.
- **Decisions on `sglang/clef`** are SGLang, launched with `--enable-metrics`, and read with SGLang's map: requests running and waiting, the prompt tokens a state and its questions become. A System 1 model writes no text, so its generated-token counters stay near zero; nobody here has read `/metrics` off a running Clef instance yet, so which of SGLang's names move for it is not known.
- **Laya** publishes no Prometheus endpoint (`metrics: null`), and the panel says so.
- **ACE-Step** publishes no Prometheus endpoint (its spec says `metrics:
  null`); its queue is JSON at `GET /v1/stats`. The panel says the engine
  publishes no metrics, as for any engine that does not.

The hint on "running" names pictures, clips, phrases and songs: an engine
that makes one at a time may count the ones waiting their turn.

`GET /api/deployments/{id}/metrics` returns the window (MCP
`get_deployment_metrics`). A run's page, on its Overview tab, shows one small chart per reading, headed by the newest value (the one under
the pointer while a chart is hovered), and under them the counters since the engine started. A window nobody asked
anything in is one sentence, *Idle: no requests in the last 60 minutes*, not five lines at zero.

## What is deliberately not collected

**No persistence.** The window lives in one process and nowhere else.
Restarting Spark Pulse loses it, and the UI says so behind the panel's tip rather than
implying a history that survives. There is no database, no file, no retention
policy, no migration and no corruption-recovery path — because there is nothing
on disk to recover. If you want to know what happened last Tuesday, see
[Longer than an hour](#longer-than-an-hour).

**No percentiles.** No mapped engine exposes a pre-computed percentile. Every
latency they publish is a cumulative histogram (`_bucket`/`_sum`/`_count`), and
a p95 requires `histogram_quantile` over a *range* of scrapes. Deriving one
from a bucket midpoint would be making up a number, so the histograms are not
read at all.

**No restart series.** A deployment record carries one `started_at` and one
`stopped_at`, overwritten on every transition, so the timing of every earlier
attempt is already destroyed. `generation` counts attempts; it cannot become a
series, and it is not drawn as one. (Docker's own `RestartCount` is
structurally zero here: ranks run with `restart_policy: no` by design, because
a rank is one member of a sharded gang.)

**No check success rate.** Nothing runs a periodic health check. On a single
box such a rate reads 100% until it reads 0%, which is the status badge with
extra steps.

## Two rules about honesty

**A counter reset is not a spike.** vLLM removed its tokens-per-second gauges,
so throughput exists only as a difference between two counter samples. When an
engine restarts its counters return to zero and the difference goes negative.
That interval has no rate — the tokens served before the restart are
unknowable — so the rate is `null`, the reading is flagged `counter_reset`, and
the chart breaks the line and shades the interval instead of drawing a cliff.

**A gap is not a straight line.** The sparkline's x axis is each sample's
timestamp, not its index. A silence — a browser reconnect, a sampler that could
not reach the engine — is drawn as wide as it was long, with the stroke cut and
the interval shaded. Nothing is interpolated across it.

**A small change is drawn small.** The y axis starts at zero and ends at a round
number above the peak, or at 100 for a percentage. Scaled to its own low and
peak, 37.9 → 38 tokens a second was a cliff.

## When there is nothing to show

The API answers with `available: false`, a machine-readable `reason` and a
sentence in `detail`, and the UI prints the sentence. The reasons:

| `reason` | Means |
|---|---|
| `not_running` | The deployment is not serving, so there is no engine to ask. |
| `no_endpoint` | The engine declares no metrics path. |
| `not_enabled` | SGLang started without `--enable-metrics` — see below. |
| `unreachable` | The endpoint did not answer. It may still be starting. |
| `unrecognised` | It answered, but published no metric this build knows. |

None of these ever appends a placeholder reading.

## SGLang and `--enable-metrics`

SGLang mounts `/metrics` only when the server is launched with
`--enable-metrics`; without it the route does not exist. The engine index's
SGLang specs (`spark-pulse-engine`, `engines/sglang/engine.yaml` and its
variants) pass the flag in their `serve` line, so a run made from them is
charted. A run launched without it — an older index, an override index, a
fork's spec — reports `not_enabled` with an explanation rather than an empty
chart. The check reads the run's own rendered launch command, so it follows
whatever spec the run was made from.
Simulation's generic `sglang` spec (`spark_pulse/mock/engines/sglang.yaml`)
omits the flag on purpose, so that path stays exercised.

vLLM needs no such flag: its Prometheus endpoint is mounted on the same app as
the API and is on by default (`--disable-log-stats` turns it off).

## Longer than an hour

Run Prometheus. Both engines speak it natively and both ship a compose file, a
`prometheus.yaml` and a Grafana dashboard for exactly this; reimplementing that
here would be a worse Prometheus. A minimal scrape config:

```yaml
scrape_configs:
  - job_name: spark-pulse-engines
    scrape_interval: 5s
    static_configs:
      # One target per deployment: the host, and the deployment's API port.
      - targets: ["127.0.0.1:9000"]
```

The port is the one shown on the deployment's row. With Prometheus in front of
the same endpoint, `histogram_quantile(0.95, sum by (le) (rate(vllm:time_to_first_token_seconds_bucket[5m])))`
is a real p95 — which is why this build does not pretend to offer one.
