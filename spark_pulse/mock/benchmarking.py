"""Mock benchmarking — returns realistic pre-canned results for simulation mode."""

import json
import logging
import random
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock

from spark_pulse.tools.benchmarking import (  # noqa: F401 — re-exported, not re-implemented
    ACTIVE_STATUSES,
    BenchmarkBusy,
    DECISION_DEFAULTS,
    EMBEDDING_DEFAULTS,
    ENERGY_ITEM,
    MEDIA_DEFAULTS,
    MEDIA_KINDS,
    MIN_HOST_SAMPLES,
    MUSIC_DEFAULTS,
    SPEECH_DEFAULTS,
    SPEECH_TEXTS,
    TRANSCRIPTION_DEFAULTS,
    _media_speeds,
    bench_audio,
    bench_decisions,
    benchmark_kind,
    decision_probabilities,
    decision_scores,
    fit_temperature,
    is_stale,
    latest_rows,
    mixed_kinds_reason,
    no_driver_reason,
    word_error_rate,
)

logger = logging.getLogger(__name__)

# ── Constants (must match real module for monkeypatching to work) ────────────

_RETENTION_DAYS = 90
#: Where simulation keeps its benchmarks: the package's gitignored ``data/``
#: directory, beside the simulation database (``db.default_database_url``), and
#: not a file the repository tracks. A simulation run used to rewrite
#: ``data/benchmarks.json`` and leave the checkout dirty.
_BENCHMARKS_PATH: Path = (
    Path(__file__).resolve().parent.parent / "data" / "simulation-benchmarks.json"
)
_BENCHMARKS_LOCK = FileLock(f"{_BENCHMARKS_PATH}.lock", timeout=30)

# Realistic pre-canned benchmark results keyed by model family
_BENCHMARK_MODELS: dict[str, dict] = {
    "qwen": {
        "throughput": 45.2,
        "latency_ms": 12.3,
        "decode_latency_ms": 7.1,
        "prefill_speed": 320.5,
    },
    "gpt": {
        "throughput": 52.8,
        "latency_ms": 10.1,
        "decode_latency_ms": 5.9,
        "prefill_speed": 385.2,
    },
    "minimax": {
        "throughput": 38.5,
        "latency_ms": 14.7,
        "decode_latency_ms": 8.3,
        "prefill_speed": 290.1,
    },
    "glm": {
        "throughput": 41.3,
        "latency_ms": 13.2,
        "decode_latency_ms": 7.8,
        "prefill_speed": 310.4,
    },
}


def _host_results(kind: str, seconds: float) -> dict[str, Any]:
    """What a GB10 would have read while ``seconds`` of one item ran.

    The keys the real `_host_figures` and `_ready_seconds` add, with the
    figures a unified-memory node gives: no GPU memory, node memory instead.
    """
    power = 62.0 * (0.95 + random.random() * 0.1)
    return {
        "node_memory_peak_gb": 67.4,
        "node_memory_rise_gb": 1.2,
        "gpu_memory_peak_gb": None,
        "gpu_utilization_mean": 91.0,
        "gpu_utilization_peak": 99.0,
        "gpu_power_mean_w": round(power, 1),
        "gpu_energy_wh_per_item": float(f"{power * seconds / 3600:.3g}"),
        "gpu_energy_item": ENERGY_ITEM.get(kind, "run"),
        "host_samples": max(MIN_HOST_SAMPLES, int(seconds)),
        "ready_seconds": 95.0,
    }


def tool_status() -> dict[str, Any]:
    """Simulation measures nothing for real, so the tool is never missing here."""
    return {
        "available": True,
        "reason": "",
        "install": "pip install 'spark-pulse[benchmarking]'",
    }


def _load() -> list[dict]:
    if not _BENCHMARKS_PATH.exists():
        return []
    try:
        with open(_BENCHMARKS_PATH) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return []


def _save(data: list[dict]) -> None:
    _BENCHMARKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _BENCHMARKS_PATH.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.rename(_BENCHMARKS_PATH)


@contextmanager
def _atomic_benchmarks():
    """Context manager for atomic read-modify-write of the benchmarks file."""
    with _BENCHMARKS_LOCK:
        data = _load()
        yield data
        _save(data)


def _pick_model_name(recipe_id: str, recipe_name: str) -> dict:
    """Pick canned results based on recipe model name."""
    text = (recipe_id + " " + recipe_name).lower()
    for key, result in _BENCHMARK_MODELS.items():
        if key in text:
            return result
    return _BENCHMARK_MODELS["qwen"]


def _chat_results(recipe_id: str, recipe_name: str) -> dict:
    """Canned figures of a chat benchmark, by the recipe's model family."""
    model_results = _pick_model_name(recipe_id, recipe_name)
    variation = 0.95 + random.random() * 0.1
    return {
        "throughput": round(model_results["throughput"] * variation, 2),
        "latency_ms": round(model_results["latency_ms"] * variation, 2),
        "decode_latency_ms": round(model_results["decode_latency_ms"] * variation, 2),
        "prefill_speed": round(model_results["prefill_speed"] * variation, 1),
        "kind": "chat",
        **_host_results("chat", 120.0),
    }


def run_benchmark(
    deployment_id: str,
    baseline_id: str | None = None,
    params: dict | None = None,
    recipe_id: str = "",
    recipe_name: str = "",
) -> dict:
    """Run a mock benchmark — returns completed results immediately."""
    params = params or {}
    benchmark_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    benchmark_record: dict = {
        "benchmark_id": benchmark_id,
        "deployment_id": deployment_id,
        "recipe_id": recipe_id,
        "recipe_name": recipe_name,
        "baseline_id": baseline_id,
        "status": "completed",
        "started_at": now,
        "completed_at": now,
        "params": params,
        "results": _chat_results(recipe_id, recipe_name),
    }
    _name_engine(benchmark_record["results"], deployment_id)

    with _atomic_benchmarks() as benchmarks:
        benchmarks.append(benchmark_record)
        logger.info(
            "Mock benchmark %s completed for deployment %s", benchmark_id, deployment_id
        )

    return benchmark_record


def create_benchmark(
    deployment_id: str,
    baseline_id: str | None = None,
    params: dict | None = None,
    recipe_id: str = "",
    recipe_name: str = "",
) -> dict:
    """Mock: creates a benchmark record with status='running'."""
    logger.info("Mock create_benchmark called for deployment %s", deployment_id)
    now = datetime.now(timezone.utc).isoformat()
    benchmark_id = str(uuid.uuid4())
    record: dict = {
        "benchmark_id": benchmark_id,
        "deployment_id": deployment_id,
        "recipe_id": recipe_id,
        "recipe_name": recipe_name,
        "baseline_id": baseline_id,
        "status": "running",
        "started_at": now,
        "completed_at": None,
        "params": params or {},
    }
    with _atomic_benchmarks() as benchmarks:
        for other in benchmarks:
            if (
                other.get("deployment_id") == deployment_id
                and other.get("status") in ACTIVE_STATUSES
                and not is_stale(other)
            ):
                raise BenchmarkBusy(
                    f"benchmark {other['benchmark_id']} is still measuring run "
                    f"{deployment_id}; wait for it to finish, then start another"
                )
        benchmarks.append(record)
    return record


def sweep_interrupted() -> int:
    """Simulation runs a benchmark to the end inside one request: none is cut short."""
    return 0


def start_sweeper() -> None:
    """Nothing to sweep in simulation."""


def stop_sweeper() -> None:
    """Nothing to stop in simulation."""


#: Seconds for one picture or clip in simulation: the order of what a GB10
#: measured (a klein picture, a short LTX clip), so a page drawn from it reads
#: like the real thing.
_MEDIA_SECONDS = {"image": 2.1, "video": 68.0}


def _deployment(deployment_id: str) -> dict:
    """The simulated run a benchmark names, or nothing."""
    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    try:
        return tools.deploy_dispatch.get_deployment(deployment_id) or {}
    except Exception:  # noqa: BLE001 — unknown is chat on no engine
        return {}


def _canned_kind(deployment_id: str) -> str | None:
    """The kind when the run serves one with canned results here, else ``None``."""
    kind = str(_deployment(deployment_id).get("serves") or "")
    return (
        kind
        if kind in MEDIA_KINDS or kind in _AUDIO_RESULTS or kind == "embedding"
        else None
    )


def _name_engine(results: dict, deployment_id: str) -> dict:
    """``results`` with the run's engine in it, as the real module records it."""
    engine = str(_deployment(deployment_id).get("engine") or "")
    if engine:
        results.setdefault("engine", engine)
    return results


#: What a simulated clip says of itself, as `_clip_facts` reads a real one:
#: three seconds asked for is 73 frames at 24 a second on a GB10's engines.
_CLIP_SAID = {"size": "1280x704", "fps": 24.0}


def _media_results(kind: str, params: dict) -> dict:
    """Canned figures in the shape the real driver answers."""
    defaults = MEDIA_DEFAULTS[kind]
    count = max(1, min(int(params.get("requests") or defaults["requests"]), 20))
    base = _MEDIA_SECONDS[kind]
    seconds = [round(base * (0.95 + random.random() * 0.1), 2) for _ in range(count)]
    mean = sum(seconds) / len(seconds)
    settings = {
        k: params[k]
        for k in ("size", "steps", "seconds", "num_frames", "fps", "guidance_scale")
        if params.get(k) is not None
    }
    for key in ("size", "seconds"):
        if key in defaults and "num_frames" not in settings:
            settings.setdefault(key, defaults[key])
    tests: list[dict[str, Any]] = [
        {"seconds": s, "at": round(i * base, 2), "bytes": 150000}
        for i, s in enumerate(seconds)
    ]
    if kind == "video":
        # A clip names its own frame size and rate; the request does not.
        frames = int(settings.get("num_frames") or int(settings["seconds"]) * 24 + 1)
        said = {**_CLIP_SAID, "num_frames": frames, "seconds": frames / 24}
        for test in tests:
            test["clip"] = said
    return {
        "tool": "spark-pulse",
        "kind": kind,
        "model": "simulated",
        "seconds_per_item": round(mean, 2),
        "seconds_min": min(seconds),
        "seconds_max": max(seconds),
        "items_per_minute": round(60.0 / mean, 2),
        "items": count,
        "warmup_seconds": (
            round(base * 1.4, 2) if params.get("warmup", defaults["warmup"]) else None
        ),
        **_media_speeds(kind, settings, tests, mean),
        "settings": settings,
        "prompt": str(params.get("prompt") or defaults["prompt"]),
        "tests": tests,
        **_host_results(kind, mean),
    }


def _embedding_results(params: dict) -> dict:
    """Canned figures in the shape the real embedding driver answers."""
    d = EMBEDDING_DEFAULTS
    count = max(1, min(int(params.get("requests") or d["requests"]), 1000))
    batch = max(1, int(params.get("batch_size") or d["batch_size"]))
    words = max(1, int(params.get("words") or d["words"]))
    per_text_tokens = round(words * 1.3)
    seconds = [
        round(0.004 * batch * (0.95 + random.random() * 0.1), 3) for _ in range(count)
    ]
    total = sum(seconds)
    tokens = per_text_tokens * batch * count
    return {
        "tool": "spark-pulse",
        "kind": "embedding",
        "model": "simulated",
        "requests_per_second": round(count / total, 2),
        "texts_per_second": round(batch * count / total, 2),
        "tokens_per_second": round(tokens / total, 1),
        "seconds_per_request": round(total / count, 3),
        "seconds_min": min(seconds),
        "seconds_max": max(seconds),
        "requests": count,
        "texts": batch * count,
        "tokens": tokens,
        "dimensions": 2560,
        "warmup_seconds": (
            round(0.006 * batch, 3) if params.get("warmup", d["warmup"]) else None
        ),
        "settings": {"batch_size": batch, "words": words},
        "tests": [
            {"seconds": s, "at": round(i * 0.07, 2), "tokens": per_text_tokens * batch}
            for i, s in enumerate(seconds)
        ],
        **_host_results("embedding", total / count),
    }


def _speech_results(params: dict) -> dict:
    """Canned figures in the shape the real speech driver answers.

    The order of what a GB10 measured for Qwen3-TTS 1.7B: about 0.4 s of work
    for a second of speech, the first sound in 60 ms.
    """
    d = SPEECH_DEFAULTS
    count = max(1, min(int(params.get("requests") or d["requests"]), 50))
    stream = bool(params.get("stream", d["stream"]))
    tests = []
    for i in range(count):
        audio = round(4.2 * (0.9 + random.random() * 0.2), 2)
        tests.append(
            {
                "seconds": round(audio * 0.41, 3),
                "at": round(i * 2.0, 2),
                "bytes": int(audio * 48000),
                "audio_seconds": audio,
                "sample_rate": 24000,
            }
        )
    seconds = [t["seconds"] for t in tests]
    mean = sum(seconds) / count
    audio = sum(t["audio_seconds"] for t in tests) / count
    texts = [str(params["text"])] if params.get("text") else list(SPEECH_TEXTS)
    settings = {"response_format": str(params.get("response_format") or "wav")}
    settings["voice"] = str(params.get("voice") or "vivian")
    if params.get("language"):
        settings["language"] = str(params["language"])
    return {
        "tool": "spark-pulse",
        "kind": "speech",
        "model": "simulated",
        "seconds_per_item": round(mean, 3),
        "seconds_min": min(seconds),
        "seconds_max": max(seconds),
        "items_per_minute": round(60.0 / mean, 2),
        "items": count,
        "warmup_seconds": 2.4 if params.get("warmup", d["warmup"]) else None,
        "audio_seconds": round(audio, 2),
        "compute_seconds_per_audio_second": round(mean / audio, 3),
        "first_audio_seconds": 0.058 if stream else None,
        "sample_rate": 24000,
        "settings": {**settings, "stream": stream},
        "prompt": " / ".join(texts),
        "tests": tests,
        **_host_results("speech", mean),
    }


def _transcription_results(params: dict) -> dict:
    """Canned figures in the shape the real transcription driver answers.

    The order of Whisper large-v3-turbo on a GB10: 0.03 s of work for a second
    of audio, a few words in a hundred wrong.
    """
    d = TRANSCRIPTION_DEFAULTS
    count = max(1, min(int(params.get("requests") or d["requests"]), 100))
    language = str(params.get("language") or d["language"])
    clip = bench_audio().get(language) or bench_audio()["en"]
    api = str(params.get("api") or d["api"])
    api = "transcriptions" if api == "auto" else api
    length = 10.8 if language == "en" else 11.5
    seconds = [
        round(length * 0.03 * (0.9 + random.random() * 0.2), 3) for _ in range(count)
    ]
    mean = sum(seconds) / count
    return {
        "tool": "spark-pulse",
        "kind": "transcription",
        "model": "simulated",
        "seconds_per_item": round(mean, 3),
        "seconds_min": min(seconds),
        "seconds_max": max(seconds),
        "items_per_minute": round(60.0 / mean, 2),
        "items": count,
        "warmup_seconds": 0.9 if params.get("warmup", d["warmup"]) else None,
        "audio_seconds": length,
        "compute_seconds_per_audio_second": round(mean / length, 3),
        "api": api,
        "word_error_rate": 0.0625,
        "settings": {"language": language, "api": api},
        "prompt": clip["text"],
        "tests": [
            {
                "seconds": s,
                "at": round(i * 0.5, 2),
                "audio_seconds": length,
                "word_error_rate": 0.0625,
                "text": clip["text"],
            }
            for i, s in enumerate(seconds)
        ],
        **_host_results("transcription", mean),
    }


def _music_results(params: dict) -> dict:
    """Canned figures in the shape the real music driver answers.

    The order of ACE-Step 1.5 on a GB10: a 30-second song in about 9 s.
    """
    d = MUSIC_DEFAULTS
    count = max(1, min(int(params.get("requests") or d["requests"]), 10))
    seconds = max(5, min(int(params.get("seconds") or d["seconds"]), 600))
    lyrics = params.get("lyrics", d["lyrics"])
    tests = [
        {
            "seconds": round(seconds * 0.3 * (0.95 + random.random() * 0.1), 2),
            "at": round(i * 10.0, 2),
            "bytes": seconds * 192000,
            "audio_seconds": float(seconds),
        }
        for i in range(count)
    ]
    mean = sum(t["seconds"] for t in tests) / count
    return {
        "tool": "spark-pulse",
        "kind": "music",
        "model": "simulated",
        "seconds_per_item": round(mean, 2),
        "seconds_min": min(t["seconds"] for t in tests),
        "seconds_max": max(t["seconds"] for t in tests),
        "items_per_minute": round(60.0 / mean, 2),
        "items": count,
        "warmup_seconds": 80.0 if params.get("warmup") else None,
        "audio_seconds": float(seconds),
        "compute_seconds_per_audio_second": round(mean / seconds, 3),
        "api": "speech",
        "settings": {"seconds": seconds, "instrumental": not lyrics, "api": "speech"},
        "prompt": str(params.get("prompt") or d["prompt"]),
        "tests": tests,
        **_host_results("music", mean),
    }


def _decision_results(params: dict) -> dict:
    """Canned figures in the shape the real decision driver answers.

    The order of Clef-Flash on a GB10: about nine answers in ten right, well
    calibrated as it comes, a tenth of a second a question and a fifth for ten
    questions about one state.
    """
    d = DECISION_DEFAULTS
    language = str(params.get("language") or d["language"])
    rows = bench_decisions(language if language in ("en", "ru") else "all")
    batch = max(1, min(int(params.get("batch_size") or d["batch_size"]), 32))
    seconds = [round(0.093 * (0.9 + random.random() * 0.2), 4) for _ in rows]
    mean = sum(seconds) / len(seconds)
    ordered = sorted(seconds)
    scored = sum(1 for r in rows if r["split"] == "test")
    return {
        "tool": "spark-pulse",
        "kind": "decision",
        "model": "simulated",
        "api": "systemone",
        "seconds_per_item": ordered[len(ordered) // 2],
        "seconds_min": ordered[0],
        "seconds_max": ordered[-1],
        "items_per_minute": round(60.0 / mean, 1),
        "items": len(seconds),
        "warmup_seconds": 0.4 if params.get("warmup", d["warmup"]) else None,
        "questions_scored": scored,
        "questions_dev": len(rows) - scored,
        "accuracy": 0.8917,
        "accuracy_choice": 0.95,
        "accuracy_noul": 0.925,
        "accuracy_score": 0.8,
        "brier": 0.146,
        "brier_calibrated": 0.142,
        "ece": 0.037,
        "ece_calibrated": 0.024,
        "temperatures": {"choice": 1.0, "noul": 0.87, "score": 1.15},
        "question_seconds_p50": ordered[len(ordered) // 2],
        "question_seconds_p95": ordered[int(len(ordered) * 0.95)],
        "batch_seconds_p50": 0.189,
        "batch_seconds_p95": 0.214,
        "batch_size": batch,
        "settings": {
            "language": language,
            "batch_size": batch,
            "latency_requests": 20,
            "min_seconds": float(params.get("min_seconds", d["min_seconds"]) or 0),
        },
        "tests": [
            {"seconds": s, "at": round(i * 0.1, 2)} for i, s in enumerate(seconds)
        ],
        **_host_results("decision", mean),
    }


#: The audio kinds simulation answers with canned figures, and how.
_AUDIO_RESULTS = {
    "speech": _speech_results,
    "transcription": _transcription_results,
    "music": _music_results,
    "decision": _decision_results,
}


def execute_benchmark(benchmark_id: str) -> None:
    """Mock: completes a running benchmark, mimicking llama_benchy behavior."""
    with _atomic_benchmarks() as benchmarks:
        for b in benchmarks:
            if b["benchmark_id"] == benchmark_id and b.get("status") == "running":
                params = b.get("params", {})
                canned = _canned_kind(b.get("deployment_id", ""))
                if canned:
                    b["status"] = "completed"
                    b["completed_at"] = datetime.now(timezone.utc).isoformat()
                    b["results"] = _name_engine(
                        (
                            _embedding_results(params)
                            if canned == "embedding"
                            else (
                                _AUDIO_RESULTS[canned](params)
                                if canned in _AUDIO_RESULTS
                                else _media_results(canned, params)
                            )
                        ),
                        b.get("deployment_id", ""),
                    )
                    return
                try:
                    try:
                        # Try to use llama_benchy if available (mimics real behavior)
                        import llama_benchy  # noqa: F401
                    except ImportError:
                        # `tool_status` says the tool is never missing in
                        # simulation, and the router believed it: a chat
                        # benchmark that then failed as "not installed" left
                        # a simulated Summary with no chat row at all. The
                        # canned figures instead, as for every other kind.
                        b["status"] = "completed"
                        b["completed_at"] = datetime.now(timezone.utc).isoformat()
                        b["results"] = _name_engine(
                            _chat_results(
                                b.get("recipe_id", ""), b.get("recipe_name", "")
                            ),
                            b.get("deployment_id", ""),
                        )
                        return

                    bench_results = llama_benchy.run(
                        target=f"http://localhost:{params.get('port', 8000)}",
                        model_name=params.get("model", "unknown"),
                        benchmarks=params.get("benchmarks", ["throughput", "latency"]),
                        context_length=params.get("context_length", 4096),
                    )
                    now = datetime.now(timezone.utc).isoformat()
                    b["status"] = "completed"
                    b["completed_at"] = now
                    b["results"] = _name_engine(
                        bench_results, b.get("deployment_id", "")
                    )
                except (KeyboardInterrupt, SystemExit):
                    raise
                except Exception as e:
                    now = datetime.now(timezone.utc).isoformat()
                    b["status"] = "error"
                    b["completed_at"] = now
                    b["results"] = {"error": str(e)}
                return


def list_benchmarks() -> list[dict]:
    """Return all mock benchmarks sorted by started_at descending."""
    data = _load()
    data = _purge_expired(data)
    data.sort(key=lambda b: b["started_at"], reverse=True)
    return data


def _purge_expired(data: list[dict]) -> list[dict]:
    """Remove benchmarks older than _RETENTION_DAYS."""
    if not data:
        return []
    cutoff = datetime.now(timezone.utc).timestamp() - _RETENTION_DAYS * 86400
    data = [
        b for b in data if datetime.fromisoformat(b["started_at"]).timestamp() > cutoff
    ]
    return data


def get_benchmark(benchmark_id: str) -> dict | None:
    """Return a single mock benchmark by ID."""
    for b in list_benchmarks():
        if b["benchmark_id"] == benchmark_id:
            return b
    return None


def delete_benchmark(benchmark_id: str) -> bool:
    """Remove one mock benchmark. ``False`` when there was nothing to remove.

    The simulated store is the file itself, so there is no cache to keep in
    step with it the way the real module has — rewriting the list *is* the
    eviction.
    """
    with _atomic_benchmarks() as benchmarks:
        keep = [b for b in benchmarks if b.get("benchmark_id") != benchmark_id]
        removed = len(keep) != len(benchmarks)
        benchmarks[:] = keep
    if removed:
        logger.info("Mock benchmark %s deleted", benchmark_id)
    return removed


def get_benchmarks_for_recipe(recipe_id: str) -> list[dict]:
    """Return all mock benchmarks for a recipe."""
    benchmarks = list_benchmarks()
    return [b for b in benchmarks if b.get("recipe_id") == recipe_id]


def get_recipe_latest(recipe_id: str) -> dict | None:
    """Return the latest completed benchmark for a recipe."""
    benchmarks = get_benchmarks_for_recipe(recipe_id)
    for b in benchmarks:
        if b.get("status") == "completed" and b.get("results"):
            return b
    return None


def get_latest_by_recipe() -> dict[str, dict]:
    """The summary's rows, by the real module's rule (`latest_rows`)."""
    return latest_rows(list_benchmarks())


def compare_runs(ids: list[str]) -> dict | None:
    """Compare multiple benchmark runs against each other."""
    runs: dict[str, dict] = {}
    for bid in ids:
        b = get_benchmark(bid)
        if b is None or not b.get("results"):
            return None
        runs[bid] = b

    if len(runs) < 2:
        return None
    reason = mixed_kinds_reason(runs.values())
    if reason:
        raise ValueError(reason)

    comparison: dict[str, dict[str, Any]] = {}
    all_metric_keys: set[str] = set()
    for b in runs.values():
        if b.get("results"):
            all_metric_keys.update(b["results"].keys())

    for metric in all_metric_keys:
        if metric == "error":
            continue
        values: dict[str, dict] = {}
        for bid, b in runs.items():
            val = b.get("results", {}).get(metric)
            if isinstance(val, (int, float)):
                values[bid] = {
                    "value": val,
                    "recipe_name": b.get("recipe_name", ""),
                    "started_at": b["started_at"],
                }

        if len(values) >= 2:
            ids_list = list(values.keys())
            differences: dict[str, dict[str, float]] = {}
            for i in range(len(ids_list)):
                for j in range(i + 1, len(ids_list)):
                    a, b = ids_list[i], ids_list[j]
                    v_a = values[a]["value"]
                    v_b = values[b]["value"]
                    if v_b != 0:
                        diff_pct = ((v_a - v_b) / v_b) * 100
                        differences[f"{a}_vs_{b}"] = {
                            "difference_pct": round(diff_pct, 2),
                        }
            comparison[metric] = {"values": values, "differences": differences}

    return {
        "runs": runs,
        "comparison": comparison,
        "run_ids": list(runs.keys()),
    }


def get_baseline_comparison(benchmark_id: str) -> dict | None:
    """Compute baseline comparison for a mock benchmark."""
    benchmark = get_benchmark(benchmark_id)
    if not benchmark or not benchmark.get("baseline_id"):
        return None

    baseline = get_benchmark(benchmark["baseline_id"])
    if not baseline or not baseline.get("results"):
        return None

    results = benchmark.get("results") or {}
    baseline_results = baseline.get("results") or {}

    comparison: dict[str, dict] = {}
    for key in set(list(results.keys()) + list(baseline_results.keys())):
        current_val = results.get(key)
        baseline_val = baseline_results.get(key)
        if (
            isinstance(current_val, (int, float))
            and isinstance(baseline_val, (int, float))
            and baseline_val != 0
        ):
            diff_pct = ((current_val - baseline_val) / baseline_val) * 100
            comparison[key] = {
                "current": current_val,
                "baseline": baseline_val,
                "difference_pct": round(diff_pct, 2),
            }

    return comparison


# ── Test helpers ──────────────────────────────────────────────────────────────


def _reset_cache() -> None:
    """Reset the benchmark cache (used by tests to clear state)."""
    if _BENCHMARKS_PATH.exists():
        _BENCHMARKS_PATH.unlink()
