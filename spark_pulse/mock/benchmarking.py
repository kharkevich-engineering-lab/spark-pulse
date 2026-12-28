"""Mock benchmarking — returns realistic pre-canned results for simulation mode."""

import json
import logging
import os
import random
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock

from spark_pulse.tools import benchmark_figures
from spark_pulse.tools.benchmarking import (  # noqa: F401 — re-exported, not re-implemented
    ACTIVE_STATUSES,
    BENCHY_DEFAULTS,
    BenchmarkBusy,
    DECISION_DEFAULTS,
    EMBEDDING_DEFAULTS,
    ENERGY_ITEM,
    INTERRUPTED_REASON,
    MEDIA_DEFAULTS,
    MEDIA_KINDS,
    MIN_HOST_SAMPLES,
    MUSIC_DEFAULTS,
    SPEECH_DEFAULTS,
    SPEECH_TEXTS,
    TRANSCRIPTION_DEFAULTS,
    _media_speeds,
    _refuses_token_ids,
    _summarize_benchy,
    build_comparison,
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

#: What a model family does on one GB10, one user: tokens a second generating
#: and reading a prompt. A chat benchmark in simulation is a llama-benchy report
#: made from these and read by the real `_summarize_benchy`, so what the page
#: shows follows the real path from the tool's report on.
_FAMILY_SPEED: dict[str, tuple[float, float]] = {
    "gemma": (64.0, 4300.0),
    "nemotron": (47.5, 3400.0),
    "llama": (33.0, 2600.0),
    "mistral": (58.0, 4100.0),
    "qwen": (52.8, 3900.0),
    "gpt": (61.5, 4600.0),
    "minimax": (38.5, 2900.0),
    "glm": (41.3, 3100.0),
}

#: How many users the engine takes before a user's own speed falls: total speed
#: grows with users, less than in step.
_SCALING = 0.78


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
        "install": f"{sys.executable} -m pip install 'spark-pulse[benchmarking]'",
    }


def _load() -> list[dict]:
    if not _BENCHMARKS_PATH.exists():
        return []
    try:
        with open(_BENCHMARKS_PATH) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return []
    return [_expired(record) for record in data]


def _expired(record: dict) -> dict:
    """A benchmark left measuring (``simulate: measuring``) past the stale limit ends.

    As the real sweeper ends one nothing is running any more: an error that says
    so, which can be deleted and no longer holds its run.
    """
    if not is_stale(record):
        return record
    done = {k: v for k, v in record.items() if k != "progress"}
    done["status"] = "error"
    done["completed_at"] = datetime.now(timezone.utc).isoformat()
    done["results"] = {"error": INTERRUPTED_REASON}
    return done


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


def _family_speed(recipe_id: str, recipe_name: str) -> tuple[float, float]:
    """Decode and prompt speed for a recipe's model family."""
    text = (recipe_id + " " + recipe_name).lower()
    for key, speeds in _FAMILY_SPEED.items():
        if key in text:
            return speeds
    # An unnamed family reads at what a model of its size does on a GB10:
    # decode is bound by reading the weights, so it falls with their number.
    size = re.search(r"(\d+(?:\.\d+)?)\s*b\b", text)
    if size and float(size.group(1)) > 0:
        decode = round(700 / float(size.group(1)) ** 0.85, 1)
        return decode, round(decode * 70, 0)
    return _FAMILY_SPEED["qwen"]


#: How many reports each run has been asked for: the position in its noise.
_reports: dict[str, int] = {}
_reports_lock = threading.Lock()


def _noise(deployment_id: str, recipe_id: str) -> float:
    """The run-to-run wobble of one simulated report, 0.97 to 1.03.

    Deterministic: the same run asked the same number of times wobbles the
    same way. A measurement of a setting compares reports, and with fresh
    randomness each time a simulated "no measurable difference" came out as a
    small but real slowdown one run in twenty, which no test can wait out.
    """
    with _reports_lock:
        n = _reports[deployment_id] = _reports.get(deployment_id, 0) + 1
    return 0.97 + random.Random(f"{recipe_id}/{n}").random() * 0.06


def _clock_speed(deployment_id: str) -> float:
    """What a graphics clock limit on the run's node does to its speed: about
    1% at 2200 of 3003 MHz, and nothing without one."""
    from spark_pulse.mock import helper_sim, profiles  # noqa: PLC0415

    deployment = _deployment(deployment_id)
    nodes = deployment.get("nodes") or []
    if not nodes:
        return 1.0
    address = str(nodes[0])
    held = helper_sim.clock_reduction(
        address, profiles.profile_for(address).gpu_graphics_clock_max_mhz
    )
    return 1.0 - 0.04 * held


def _levels(params: dict, key: str) -> list[int]:
    value = params.get(key, BENCHY_DEFAULTS[key])
    return [int(v) for v in (value if isinstance(value, (list, tuple)) else [value])]


def _stat(mean: float) -> dict[str, Any]:
    return {"mean": mean, "std": round(mean * 0.02, 3), "values": [mean]}


def _benchy_report(
    params: dict, recipe_id: str, recipe_name: str, deployment_id: str = ""
) -> dict:
    """A llama-benchy 0.4 report for the grid ``params`` asks for.

    Decode speed falls a little with context and total speed grows with users
    by `_SCALING`; the first token waits for the whole prompt to be read.
    """
    decode, prompt_speed = _family_speed(recipe_id, recipe_name)
    noise = _noise(deployment_id, recipe_id) * _clock_speed(deployment_id)
    entries = []
    for depth in _levels(params, "depth"):
        for pp in _levels(params, "pp"):
            for tg in _levels(params, "tg"):
                for users in _levels(params, "concurrency"):
                    tokens = depth + pp
                    reads = prompt_speed / (1 + tokens / 60000) * noise
                    total = decode * users**_SCALING / (1 + depth / 90000) * noise
                    entries.append(
                        {
                            "concurrency": users,
                            "context_size": depth,
                            "prompt_size": pp,
                            "response_size": tg,
                            "is_context_prefill_phase": False,
                            "pp_throughput": _stat(round(reads * users**0.6, 2)),
                            "pp_req_throughput": _stat(round(reads, 2)),
                            "tg_throughput": _stat(round(total, 2)),
                            "tg_req_throughput": _stat(round(total / users, 2)),
                            "peak_throughput": _stat(round(total * 1.12, 2)),
                            "e2e_ttft": _stat(
                                round(45 + tokens / reads * 1000 * users**0.5, 1)
                            ),
                        }
                    )
    return {
        "version": "0.4.0",
        "latency_mode": "api",
        "latency_ms": 2.5,
        "model": "simulated",
        "prefix_caching_enabled": False,
        "max_concurrency": max(_levels(params, "concurrency")),
        "benchmarks": entries,
    }


def _chat_results(
    params: dict, recipe_id: str, recipe_name: str, deployment_id: str = ""
) -> dict:
    """The stored shape of a chat benchmark: the real summary of a simulated report."""
    return {
        **_summarize_benchy(
            _benchy_report(params, recipe_id, recipe_name, deployment_id)
        ),
        "kind": "chat",
        "token_counting": "token_ids",
        **_host_results("chat", 120.0),
    }


#: What the engine said when a simulated benchmark is asked to fail: the answer
#: an engine gives to a field it does not know, as SGLang did to llama-benchy.
_SIMULATED_REFUSAL = (
    "every request failed, so nothing was measured: HTTP 400: "
    "return_token_ids is not a supported field"
)


def _empty_results(kind: str) -> dict:
    """What a benchmark from before an empty result was refused left behind."""
    return {
        "tool": "llama-benchy",
        "kind": kind,
        "model": "simulated",
        "tests": [
            {
                "concurrency": 1,
                "prompt_size": 512,
                "response_size": 128,
                "context_size": 0,
                "prefill_phase": False,
                "pp_tps": None,
                "tg_tps": None,
                "peak_tps": None,
                "ttft_ms": None,
            }
        ],
    }


def create_benchmark(
    deployment_id: str,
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


class BenchmarkCancelled(RuntimeError):
    """A benchmark was asked to stop and did."""


def cancel_benchmark(benchmark_id: str) -> bool:
    """Mock: a simulated benchmark finishes at once, so there is never one to stop."""
    return False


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
    """``results`` with what the run was, as the real module records it."""
    for fact, value in benchmark_figures.run_facts(_deployment(deployment_id)).items():
        results.setdefault(fact, value)
    if "token_counting" in results and _refuses_token_ids(results.get("engine")):
        # The real driver tells SGLang not to ask for token ids and the tool then
        # counts from the stream's usage: the twin takes the same decision.
        results["token_counting"] = "usage"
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


#: What ``params["simulate"]`` can ask of a simulated benchmark, so the page can
#: be seen in every state it has: the launcher never sends it.
SIMULATED_ENDINGS = ("failed", "empty", "measuring")


#: How long a simulated benchmark takes when ``SPARK_PULSE_SIM_TIME_SCALE`` is
#: set (a scale of 1 is this many seconds; the end-to-end suite uses a small
#: one, so a trial of nine legs is over in seconds). Unset, a simulated
#: benchmark is instant, as it always was.
SIM_LEG_SECONDS = 40.0
_busy: dict[str, int] = {}
_busy_lock = threading.Lock()


def running_requests(deployment_id: str) -> int:
    """Requests the simulated engine of this deployment has running: one per
    benchmark in flight on it (a benchmark sends one at a time), none otherwise.
    The simulated engine's request gauge reads this."""
    with _busy_lock:
        return _busy.get(deployment_id, 0)


def _leg_seconds() -> float:
    try:
        scale = float(os.environ.get("SPARK_PULSE_SIM_TIME_SCALE", "0") or 0)
    except ValueError:
        return 0.0
    return SIM_LEG_SECONDS * scale if scale > 0 else 0.0


def execute_benchmark(benchmark_id: str) -> None:
    """Mock: runs a benchmark for as long as the simulation's clock says, with
    the deployment's engine showing one request running meanwhile."""
    deployment_id = next(
        (
            str(b.get("deployment_id") or "")
            for b in list_benchmarks()
            if b.get("benchmark_id") == benchmark_id
        ),
        "",
    )
    with _busy_lock:
        _busy[deployment_id] = _busy.get(deployment_id, 0) + 1
    try:
        time.sleep(_leg_seconds())
        _finish_benchmark(benchmark_id)
    finally:
        with _busy_lock:
            _busy[deployment_id] = max(0, _busy.get(deployment_id, 1) - 1)


def _finish_benchmark(benchmark_id: str) -> None:
    """Mock: finishes a running benchmark with the figures the real driver would store."""
    with _atomic_benchmarks() as benchmarks:
        for b in benchmarks:
            if b["benchmark_id"] != benchmark_id or b.get("status") != "running":
                continue
            params = b.get("params", {})
            deployment_id = b.get("deployment_id", "")
            if params.get("simulate") == "measuring":
                # Never finishes: the page that shows progress is seen as it is
                # a third of the way, and stays there.
                b["progress"] = {"done": 4, "total": 12}
                return
            b["completed_at"] = datetime.now(timezone.utc).isoformat()
            ending = params.get("simulate")
            if ending == "failed":
                b["status"] = "error"
                b["results"] = {"error": _SIMULATED_REFUSAL}
                return
            b["status"] = "completed"
            canned = _canned_kind(deployment_id)
            if ending == "empty":
                results = _empty_results(canned or "chat")
            elif canned == "embedding":
                results = _embedding_results(params)
            elif canned in _AUDIO_RESULTS:
                results = _AUDIO_RESULTS[canned](params)
            elif canned:
                results = _media_results(canned, params)
            else:
                results = _chat_results(
                    params,
                    b.get("recipe_id", ""),
                    b.get("recipe_name", ""),
                    deployment_id,
                )
            b["results"] = _name_engine(results, deployment_id)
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


def compare_runs(ids: list[str], base_id: str | None = None) -> dict | None:
    """Compare benchmarks by the real module's rule (`build_comparison`)."""
    runs: dict[str, dict] = {}
    for bid in ids:
        b = get_benchmark(bid)
        if b is None:
            return None
        runs[bid] = b
    if len(runs) < 2:
        return None
    return build_comparison(runs, list_benchmarks(), base_id)


# ── Test helpers ──────────────────────────────────────────────────────────────


def _reset_cache() -> None:
    """Reset the benchmark cache (used by tests to clear state)."""
    if _BENCHMARKS_PATH.exists():
        _BENCHMARKS_PATH.unlink()
