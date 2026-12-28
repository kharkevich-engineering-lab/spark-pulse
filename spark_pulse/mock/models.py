"""Mock model catalogue — canned models and a simulated download job runner."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from spark_pulse.config import source_token_problem
from spark_pulse.tools.hub_cache import (
    STATE_ABSENT as ABSENT,
)
from spark_pulse.tools.hub_cache import (
    STATE_PARTIAL as PARTIAL,
)
from spark_pulse.tools.hub_cache import (
    STATE_VERIFIED as VERIFIED,
)
from spark_pulse.tools.models import (  # noqa: F401 — shared constants/helpers
    expired_job_ids,
    DEFAULT_SOURCES,
    EVENT_CANCELLED,
    EVENT_COMPLETED,
    EVENT_DELETED,
    EVENT_FAILED,
    EVENT_PROGRESS,
    EVENT_QUEUED,
    EVENT_REPLICATION_FAILED,
    EVENT_REPLICATION_PROGRESS,
    EVENT_REPLICATION_STARTED,
    EVENT_REPLICATION_VERIFIED,
    EVENT_STARTED,
    NARROW_FAILED,
    NARROW_NARROWED,
    NARROW_SKIPPED,
    NARROW_UNCHANGED,
    OFFLINE_ENV,
    TERMINAL_STATES,
    TOKEN_ENV_KEYS,
    DownloadInProgress,
    ManifestError,
    _notified,
    _notify_finished,
    _same_request,
    _same_target,
    add_finish_listener,
    _recipe_serves,
    gguf_quant,
    kind_from_files,
    manifest_store,
    node_repo_dir,
    publish_event,
    register_event_loop,
    remove_finish_listener,
    repo_dir_name,
    serves_by_model,
    store_marker_repo,
    store_repo,
)
from spark_pulse.tools.models import (
    worker_env as _worker_env,
)

GB = 1024**3

_SOURCES: list[dict[str, Any]] = [
    {
        "name": "hf",
        "type": "hf_hub",
        "endpoint": "https://huggingface.co",
        "token_secret": "hf_token",
    },
    {
        "name": "mirror",
        "type": "hf_hub",
        "endpoint": "https://hf-mirror.com",
        "token_secret": "hf_mirror_token",
    },
    {
        "name": "local",
        "type": "local_path",
        "path": "/models",
    },
]


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _entry(
    model_id: str,
    *,
    revision: str,
    size_bytes: int,
    days_ago: float,
    architectures: list[str],
    model_type: str,
    torch_dtype: str = "bfloat16",
    quantization: list[str] | None = None,
    quantization_method: str | None = None,
    source: str = "hf",
    source_type: str = "hf_cache",
    path: str | None = None,
    num_hidden_layers: int = 32,
    num_attention_heads: int = 32,
    num_key_value_heads: int = 8,
    hidden_size: int = 4096,
    max_position_embeddings: int = 32768,
) -> dict[str, Any]:
    cfg = {
        "architectures": architectures,
        "model_type": model_type,
        "torch_dtype": torch_dtype,
        "quantization": quantization or [],
        "quantization_method": quantization_method,
        # A plausible attention shape, so the VRAM pre-flight has something to
        # size in simulation. Without it every simulated check reports "the
        # model config does not describe its attention" — honest, but it means
        # the e2e run and every demo only ever exercise the unknown path.
        # Grouped-query, which is what almost every current model is.
        "num_hidden_layers": num_hidden_layers,
        "num_attention_heads": num_attention_heads,
        "num_key_value_heads": num_key_value_heads,
        "hidden_size": hidden_size,
        "max_position_embeddings": max_position_embeddings,
    }
    snapshot = (
        path
        or f"/home/user/.cache/huggingface/hub/{repo_dir_name(model_id)}/snapshots/{revision}"
    )
    return {
        "id": model_id,
        "source": source,
        "source_type": source_type,
        "path": snapshot,
        "repo_path": f"/home/user/.cache/huggingface/hub/{repo_dir_name(model_id)}",
        "revision": revision,
        "revisions": (
            []
            if source_type == "local_path"
            else [
                {
                    "revision": revision,
                    "path": snapshot,
                    "size_bytes": size_bytes,
                    "last_modified": _iso(days_ago),
                    "refs": ["main"],
                    "config": cfg,
                }
            ]
        ),
        "size_bytes": size_bytes,
        "last_modified": _iso(days_ago),
        "config": cfg,
        "referenced_by": [],
    }


#: The GGUF repository this simulated cluster holds, the revision it holds it
#: at, and the one file inside it. Named here rather than written inline so
#: the catalogue entry, the snapshot every simulated node lists, and the tests
#: that read the resolved path all say the same thing once.
GGUF_MODEL = "PrismML/Bonsai-2-27B-GGUF"
GGUF_REVISION = "e6f708192a3b4c5d6e7f8091a2b3c4d5e6f70819"
GGUF_FILE = "Bonsai-2-27B-Q4_K_M.gguf"
GGUF_SIZE = int(16.4 * GB)


def simulated_snapshots() -> dict[str, dict[str, list[tuple[str, int]]]]:
    """What every simulated node holds, in the shape ``ListSnapshot`` answers.

    One repository, because this is about a code path rather than about a
    plausible disk: the llama.cpp plan asks the node that will load the model
    whether it holds the GGUF, and something has to be there for it to find.
    Each ``MockDockerService`` takes its own copy — two simulated nodes are
    two machines, and a removal on one must not empty the other.
    """
    repo = str(local_repo_path(GGUF_MODEL))
    return {
        repo: {
            GGUF_REVISION: [
                ("README.md", 4_096),
                (GGUF_FILE, GGUF_SIZE),
            ]
        }
    }


_CATALOGUE: list[dict[str, Any]] = [
    _entry(
        "openai/gpt-oss-120b",
        revision="3b2c9f1a4d5e6f708192a3b4c5d6e7f809a1b2c3",
        size_bytes=int(62.4 * GB),
        days_ago=3,
        architectures=["GptOssForCausalLM"],
        model_type="gpt_oss",
        torch_dtype="bfloat16",
    ),
    _entry(
        "Intel/Qwen3.5-397B-INT4-AutoRound",
        revision="a1f4c7e920b3d5687c1e2f3a4b5c6d7e8f901234",
        size_bytes=int(198.7 * GB),
        days_ago=11,
        architectures=["Qwen3MoeForCausalLM"],
        model_type="qwen3_moe",
        torch_dtype="bfloat16",
        quantization=["bits", "group_size", "quant_method", "sym"],
        quantization_method="auto-round",
    ),
    _entry(
        "QuantTrio/MiniMax-M2-AWQ",
        revision="7d8e9f0a1b2c3d4e5f60718293a4b5c6d7e8f901",
        size_bytes=int(114.2 * GB),
        days_ago=6,
        architectures=["MiniMaxM2ForCausalLM"],
        model_type="minimax",
        torch_dtype="float16",
        quantization=["bits", "group_size", "quant_method", "version"],
        quantization_method="awq",
    ),
    _entry(
        "meta-llama/Llama-3.3-70B-Instruct",
        revision="0c9b8a7d6e5f4132a1b0c9d8e7f6a5b4c3d2e1f0",
        size_bytes=int(141.1 * GB),
        days_ago=28,
        architectures=["LlamaForCausalLM"],
        model_type="llama",
    ),
    # The models the bundled recipes name. Without these the simulated Spark
    # has no model for any recipe it ships with, and every native deploy in
    # simulation is refused for a reason that has nothing to do with what is
    # being tested.
    _entry(
        "Qwen/Qwen2.5-0.5B-Instruct",
        revision="b1c2d3e4f5a60718293a4b5c6d7e8f9012345678",
        size_bytes=int(1.0 * GB),
        days_ago=2,
        architectures=["Qwen2ForCausalLM"],
        model_type="qwen2",
    ),
    _entry(
        "Qwen/Qwen3.8-27B",
        revision="c3d4e5f6a7b8091a2b3c4d5e6f708192a3b4c5d6",
        size_bytes=int(54.2 * GB),
        days_ago=4,
        architectures=["Qwen3ForCausalLM"],
        model_type="qwen3",
    ),
    _entry(
        "Qwen/Qwen3.5-35B-A3B-FP8",
        revision="d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708",
        size_bytes=int(38.9 * GB),
        days_ago=9,
        architectures=["Qwen3MoeForCausalLM"],
        model_type="qwen3_moe",
        quantization=["activation_scheme", "fmt", "quant_method"],
        quantization_method="fp8",
    ),
    _entry(
        "Qwen/Qwen3-Embedding-4B",
        revision="f60718293a4b5c6d7e8f9012a3b4c5d6e7f80912",
        size_bytes=int(8.1 * GB),
        days_ago=7,
        architectures=["Qwen3ForCausalLM"],
        model_type="qwen3",
    ),
    # The GGUF repository. llama.cpp is the one engine the control plane
    # resolves a *file* for rather than handing over a repository id, so
    # without a GGUF in the catalogue every simulated llama.cpp plan would
    # only ever exercise the fallback — and the fallback is the path that
    # downloads the model twice.
    _entry(
        GGUF_MODEL,
        revision=GGUF_REVISION,
        size_bytes=GGUF_SIZE,
        days_ago=5,
        architectures=["BonsaiForCausalLM"],
        model_type="bonsai",
        quantization=["quant_method"],
        quantization_method="gguf",
    ),
    _entry(
        "local-team/internal-8b-sft",
        revision="local",
        size_bytes=int(16.3 * GB),
        days_ago=1,
        architectures=["LlamaForCausalLM"],
        model_type="llama",
        source="local",
        source_type="local_path",
        path="/models/local-team/internal-8b-sft",
    ),
]

_deleted: set[str] = set()
#: Models a simulated download has fetched, listed alongside the canned
#: catalogue. Simulation has to model the *consequence* of a download and not
#: just its progress bar: something waiting for the model to arrive — a deploy
#: scheduled behind it — is only exercised if the model actually turns up.
_downloaded: list[dict[str, Any]] = []
_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()
_cancelled: set[str] = set()

#: Models a simulated node holds because a download ran *on it* (#287):
#: model -> {node address: revision}. Presence reads it, so a model that never
#: touched the control node's catalogue still verifies where it landed.
_node_downloads: dict[str, dict[str, str]] = {}

_TICK_SECONDS = 0.4
_TICKS = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Sources ──────────────────────────────────────────────────────────────────


def list_sources() -> list[dict[str, Any]]:
    return [dict(s) for s in _SOURCES]


def save_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    global _SOURCES
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in sources or []:
        if not isinstance(raw, dict):
            raise ValueError("Each source must be an object")
        name = str(raw.get("name", "")).strip()
        stype = str(raw.get("type", "hf_hub")).strip()
        if not name:
            raise ValueError("Source name is required")
        if name in seen:
            raise ValueError(f"Duplicate source name: {name}")
        if stype not in ("hf_hub", "local_path"):
            raise ValueError(f"Unknown source type: {stype}")
        entry: dict[str, Any] = {"name": name, "type": stype}
        if stype == "hf_hub":
            entry["endpoint"] = (
                str(raw.get("endpoint", "")).strip() or "https://huggingface.co"
            )
            secret = str(raw.get("token_secret", "") or "").strip()
            problem = source_token_problem(secret, entry["endpoint"])
            if problem:
                raise ValueError(f"Source '{name}': {problem}")
            entry["token_secret"] = secret
        else:
            path = str(raw.get("path", "")).strip()
            if not path:
                raise ValueError(f"Source '{name}' of type local_path needs a path")
            entry["path"] = path
        seen.add(name)
        cleaned.append(entry)
    _SOURCES = cleaned
    return list_sources()


def get_source(name: str | None) -> dict[str, Any]:
    sources = list_sources()
    if not name:
        return sources[0]
    for s in sources:
        if s.get("name") == name:
            return s
    raise ValueError(f"Unknown model source: {name}")


# ── Catalogue ────────────────────────────────────────────────────────────────


def hf_home():
    from pathlib import Path

    return Path("/home/user/.cache/huggingface")


def hub_dir():
    return hf_home() / "hub"


def local_repo_path(model_id: str):
    """The simulated cache entry for ``model_id`` — under the mock ``hub_dir``.

    Mirrors ``tools.models.local_repo_path`` so a caller reaching it through
    the switch gets a path under this simulated host's hub rather than an
    ``AttributeError``. It lines up with the ``repo_path`` the catalogue
    entries carry.
    """
    return hub_dir() / repo_dir_name(model_id)


def _recipe_index() -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    try:
        from spark_pulse import tools

        recipes = tools.recipes.list_recipes()
    except Exception:
        return index
    for recipe in recipes or []:
        model = str(recipe.get("model") or "").strip()
        if not model or model == "unknown":
            continue
        index.setdefault(model.lower(), []).append(
            str(recipe.get("id") or recipe.get("name") or "")
        )
    return index


def list_models() -> list[dict[str, Any]]:
    index = _recipe_index()
    serves = _recipe_serves()
    out = []
    for entry in [*_CATALOGUE, *_downloaded]:
        if entry["id"] in _deleted:
            continue
        item = dict(entry)
        item["serves"] = serves.get(str(item["id"]).lower()) or kind_from_files(
            item["config"], embeds="embedding" in str(item["id"]).lower()
        )
        item["referenced_by"] = index.get(str(item["id"]).lower(), [])
        out.append(item)
    out.sort(key=lambda m: str(m["id"]).lower())
    return out


def get_model(model_id: str) -> dict[str, Any] | None:
    for entry in list_models():
        if entry["id"] == model_id:
            return entry
    return None


# ── Download jobs ────────────────────────────────────────────────────────────


def estimate_size(model, source, revision=None, allow_patterns=None) -> int:
    if model == GGUF_MODEL:
        return GGUF_SIZE
    # One packing of a small model, which the simulated Mac mini has room for.
    return int((4 if "gguf" in str(model).lower() else 12) * GB)


def weight_listing(model, source, revision=None):
    """One weight file of the size the simulation gives the model."""
    return {
        "files": [
            {
                "path": (
                    "model-q4.gguf"
                    if "gguf" in str(model).lower()
                    else "model.safetensors"
                ),
                "size": estimate_size(model, source, revision),
            }
        ],
        "index": None,
    }


def check_disk_space(estimated_bytes: int, target=None) -> None:
    if estimated_bytes > 10_000 * GB:
        raise ValueError(
            f"Not enough free disk space: 512.0 GB available, "
            f"{estimated_bytes / 1e9:.1f} GB required"
        )


def prune_finished_downloads(now: datetime | None = None) -> int:
    with _jobs_lock:
        stale = expired_job_ids(_jobs, now)
        for job_id in stale:
            _jobs.pop(job_id, None)
            _notified.discard(job_id)
    return len(stale)


def list_downloads() -> list[dict[str, Any]]:
    prune_finished_downloads()
    with _jobs_lock:
        jobs = [dict(j) for j in _jobs.values()]
    jobs.sort(key=lambda j: j.get("created_at") or "", reverse=True)
    return jobs


def get_download(job_id: str) -> dict[str, Any] | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def _set_job(job_id: str, **fields: Any) -> dict[str, Any] | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return None
        job.update(fields)
        return dict(job)


def _publish_job(event, job: dict[str, Any]) -> None:
    """Publish, and fire the finish hooks on a terminal state.

    The same two lines as the real module, and shared state with it: the hook
    registry lives there, so whatever registered a listener through
    ``tools.models`` is called in simulation too. Without this the auto-deploy
    behind a download would simply not happen under ``SIMULATION_MODE``, which
    is where the e2e tests and every dev server run.
    """
    publish_event(event, str(job.get("id", "")), dict(job))
    if job.get("status") in TERMINAL_STATES:
        _notify_finished(job)


def _record_downloaded(model_id: str, size_bytes: int) -> None:
    """Put a freshly downloaded model into the simulated catalogue."""
    _deleted.discard(model_id)
    if any(e["id"] == model_id for e in [*_CATALOGUE, *_downloaded]):
        return
    _downloaded.append(
        _entry(
            model_id,
            revision="simulated",
            size_bytes=size_bytes,
            days_ago=0,
            architectures=["LlamaForCausalLM"],
            model_type="llama",
        )
    )


def _simulate(job_id: str) -> None:
    queued = get_download(job_id)
    if queued is None:
        return
    total = queued["bytes_total"]
    started = _set_job(job_id, status="running", started_at=_now())
    if started:
        _publish_job(EVENT_STARTED, started)
    for tick in range(1, _TICKS + 1):
        time.sleep(_TICK_SECONDS)
        if job_id in _cancelled:
            finished = _set_job(job_id, status="cancelled", finished_at=_now())
            if finished:
                _publish_job(EVENT_CANCELLED, finished)
            return
        progressed = _set_job(
            job_id,
            bytes_done=int(total * tick / _TICKS),
            current_file=f"model-{tick:05d}-of-{_TICKS:05d}.safetensors",
        )
        if progressed:
            _publish_job(EVENT_PROGRESS, progressed)
    job = get_download(job_id)
    if job is None:
        # The job was cleared out from under this thread (a test tidying up, a
        # ``clear_finished_downloads`` racing the last tick). There is nothing
        # left to complete.
        return
    if job.get("target") == "node":
        try:
            _land_on_node(job, total)
        except Exception as exc:  # noqa: BLE001 — the job says why
            if job_id in _cancelled or getattr(exc, "error_type", "") == (
                "DownloadCancelled"
            ):
                finished = _set_job(job_id, status="cancelled", finished_at=_now())
                if finished:
                    _publish_job(EVENT_CANCELLED, finished)
                return
            failed = _set_job(
                job_id, status="failed", error=str(exc), finished_at=_now()
            )
            if failed:
                _publish_job(EVENT_FAILED, failed)
            return
    else:
        _record_downloaded(str(job["model"]), total)
    finished = _set_job(
        job_id,
        status="completed",
        bytes_done=total,
        current_file=None,
        path=f"{hub_dir()}/{repo_dir_name(job['model'])}/snapshots/simulated",
        finished_at=_now(),
    )
    if finished:
        _publish_job(EVENT_COMPLETED, finished)


def _land_on_node(job: dict[str, Any], total: int) -> None:
    """Put the model on the simulated node the job targets, through its service.

    The same call the real job makes, so the simulated agent's own refusals (a
    path that leaves the repository, a file with no hash) apply here too.
    """
    from spark_pulse import tools
    from spark_pulse.tools.download_target import node_ref

    model = str(job["model"])
    # registry-all: a job already bound to a node it chose when it started
    records = tools.node_registry.list_nodes()
    wanted = job.get("node")
    record = next(r for r in records if r.id == wanted)
    revision = _revision_of(model)
    plan = [
        {"path": "config.json", "size": 1024, "git_sha1": "a" * 40},
        {"path": "model.safetensors", "size": max(total - 1024, 0), "sha256": "b" * 64},
    ]
    service = tools.node_service.NodeServices()(node_ref(record))
    service.download_snapshot(
        node_repo_dir(model),
        model,
        revision,
        plan,
        endpoint=str(job.get("endpoint") or ""),
        parallel_files=2,
        cancel=lambda: str(job["id"]) in _cancelled,
    )
    _node_downloads.setdefault(model, {})[record.address] = revision


def _active_download_for(
    model: str, target: Any | None = None
) -> dict[str, Any] | None:
    with _jobs_lock:
        for job in _jobs.values():
            if (
                job.get("status") in ("queued", "running")
                and job.get("model") == model
                and (target is None or _same_target(job, target))
            ):
                return dict(job)
    return None


def _active_downloads_for(model: str) -> list[dict[str, Any]]:
    with _jobs_lock:
        return [
            dict(j)
            for j in _jobs.values()
            if j.get("status") in ("queued", "running") and j.get("model") == model
        ]


def start_downloads(
    model: str,
    source: str | None = None,
    revision: str | None = None,
    allow_patterns: list[str] | None = None,
    node: str | None = None,
    run_nodes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """As production: one job per node for a multi-node run the control node cannot serve."""
    model = (model or "").strip()
    if not model:
        raise ValueError("model is required")
    src = get_source(source)
    if src.get("type") != "hf_hub":
        raise ValueError(
            f"Source '{src.get('name')}' is a local path — nothing to download"
        )
    from spark_pulse.config import config
    from spark_pulse.tools import download_target

    running = _active_downloads_for(model)
    if running and not node:
        if not all(
            _same_request(j, src.get("name"), revision, allow_patterns) for j in running
        ):
            raise DownloadInProgress(running[0])
        return running

    nodes = download_target.nodes_lacking(model, run_nodes or [])
    targets = download_target.resolve_run(
        mode=config.models_download_on,
        requested_node=node,
        needed_bytes=estimate_size(model, src, revision, allow_patterns),
        run_nodes=nodes,
    )
    return [
        start_download(
            model,
            source=source,
            revision=revision,
            allow_patterns=allow_patterns,
            target=target,
        )
        for target in targets
    ]


def start_download(
    model: str,
    source: str | None = None,
    revision: str | None = None,
    allow_patterns: list[str] | None = None,
    node: str | None = None,
    deploy_node: str | None = None,
    target: Any | None = None,
) -> dict[str, Any]:
    model = (model or "").strip()
    if not model:
        raise ValueError("model is required")
    src = get_source(source)
    if src.get("type") != "hf_hub":
        raise ValueError(
            f"Source '{src.get('name')}' is a local path — nothing to download"
        )
    from spark_pulse.config import config
    from spark_pulse.tools import download_target

    # Same order as production: the running job for the model is looked up
    # before any target is decided, so a retry gets it back whatever the fleet
    # would resolve to now. See ``tools.models.start_download``.
    if target is None:
        existing = _active_download_for(model)
        if existing is not None:
            if not _same_request(
                existing, src.get("name"), revision, allow_patterns
            ) or (node and not download_target.names_job(node, existing)):
                raise DownloadInProgress(existing)
            return existing
    estimated = estimate_size(model, src, revision, allow_patterns)
    # The same decision as production, over this simulated fleet.
    if target is None:
        target = download_target.resolve(
            mode=config.models_download_on,
            requested_node=node,
            needed_bytes=estimated,
            deploy_node=deploy_node,
        )
    else:
        existing = _active_download_for(model, target)
        if existing is not None:
            if not _same_request(existing, src.get("name"), revision, allow_patterns):
                raise DownloadInProgress(existing)
            return existing
    if not target.is_node:
        check_disk_space(estimated)

    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "model": model,
        "source": src.get("name"),
        "endpoint": src.get("endpoint"),
        "revision": revision,
        "allow_patterns": allow_patterns or None,
        "status": "queued",
        "bytes_done": 0,
        "bytes_total": estimated,
        "files_total": _TICKS,
        "current_file": None,
        "path": None,
        "error": None,
        "target": target.kind,
        "node": target.node_id or None,
        "node_label": target.label or None,
        "target_reason": target.reason,
        "created_at": _now(),
        "started_at": None,
        "finished_at": None,
    }
    prune_finished_downloads()
    with _jobs_lock:
        _jobs[job_id] = job
        snapshot = dict(job)
    _publish_job(EVENT_QUEUED, snapshot)
    threading.Thread(
        target=_simulate, args=(job_id,), name=f"mock-dl-{job_id}", daemon=True
    ).start()
    return snapshot


def cancel_download(job_id: str) -> dict[str, Any] | None:
    job = get_download(job_id)
    if job is None:
        return None
    if job.get("status") in TERMINAL_STATES:
        return job
    _cancelled.add(job_id)
    if job.get("status") == "queued":
        finished = _set_job(job_id, status="cancelled", finished_at=_now())
        if finished:
            _publish_job(EVENT_CANCELLED, finished)
        return finished
    return _set_job(job_id, cancel_requested=True)


def clear_finished_downloads() -> int:
    with _jobs_lock:
        stale = [k for k, v in _jobs.items() if v.get("status") in TERMINAL_STATES]
        for k in stale:
            _jobs.pop(k, None)
            _notified.discard(k)
    return len(stale)


# ── Distribution ─────────────────────────────────────────────────────────────


def _revision_of(model_id: str) -> str:
    entry = get_model(model_id) or {}
    return str(entry.get("revision") or "simulated")


def replicate_to_nodes(
    model_id: str,
    nodes: list[str],
    ssh_user: str | None = None,
    timeout: int = 3600,
    client: Any = None,
    revision: str | None = None,
    deep: bool = False,
    force: bool = False,
    on_progress: Any = None,
    via: str | None = None,
    services: Any = None,
    lock_held: bool = False,
) -> dict[str, Any]:
    """Simulated replication, in the real function's three-state shape.

    A simulated pair has agents, so the copy is reported as the agents' own
    (a pull over the fabric) unless ``via`` forces SSH. It takes the
    repository's lock as the real one does, so a second sync of the same model
    is refused in simulation too.
    """
    if not lock_held:
        from spark_pulse.tools import repo_locks

        with repo_locks.claim(model_id, "sync it again"):
            return replicate_to_nodes(
                model_id,
                nodes,
                ssh_user=ssh_user,
                timeout=timeout,
                client=client,
                revision=revision,
                deep=deep,
                force=force,
                on_progress=on_progress,
                via=via,
                services=services,
                lock_held=True,
            )
    entry = get_model(model_id)
    if entry is None:
        raise ValueError(f"Model not in local cache: {model_id}")
    if not nodes:
        raise ValueError("No nodes specified")
    commit = revision or _revision_of(model_id)
    bytes_total = int(entry.get("size_bytes") or 0)
    results = []
    for i, node in enumerate(nodes):
        if on_progress is not None:
            on_progress(
                {
                    "model": model_id,
                    "node": node,
                    "bytes_done": bytes_total,
                    "bytes_total": bytes_total,
                }
            )
        results.append(
            {
                "node": node,
                "ok": True,
                "state": VERIFIED,
                "error": None,
                "reason": f"{42 + i} files match the manifest for {commit}",
                "revision": commit,
                "bytes_done": bytes_total,
                "bytes_total": bytes_total,
                "bytes_verified": bytes_total,
                "missing": [],
                "missing_count": 0,
                "verified_at": _now(),
                "published": True,
                "skipped": False,
                "token_sent": False,
                "duration_s": 12.5 + i,
                "transfer_via": "rsync" if via == "rsync" else "pull",
                "transfer_address": f"10.10.10.{11 + i}",
                "transfer_via_fabric": via != "rsync",
                "transfer_reason": "simulated",
                "warnings": [],
            }
        )
    return {
        "model": model_id,
        "path": f"{hub_dir()}/{repo_dir_name(model_id)}",
        "revision": commit,
        "bytes_total": bytes_total,
        "manifest_bytes": bytes_total,
        "local": {"state": VERIFIED, "revision": commit, "evidence": "manifest"},
        "results": results,
        "ok": True,
        "warnings": [],
    }


#: The mock walks the three states in order so the UI and the e2e suite meet a
#: partial replica, which is the one the old boolean could not express.
_PRESENCE_CYCLE = (VERIFIED, PARTIAL, ABSENT)


def presence(
    model_id: str,
    nodes: list[str],
    ssh_user: str | None = None,
    timeout: int = 300,
    client: Any = None,
    revision: str | None = None,
    deep: bool = False,
    services: Any | None = None,
) -> dict[str, Any]:
    entry = get_model(model_id)
    commit = revision or _revision_of(model_id)
    bytes_expected = int((entry or {}).get("size_bytes") or 0)
    rows = []
    for i, node in enumerate(nodes or []):
        state = _PRESENCE_CYCLE[i % len(_PRESENCE_CYCLE)]
        if node in _node_downloads.get(model_id, {}):
            state = VERIFIED
        elif entry is None:
            state = ABSENT
        if state == VERIFIED:
            files_present, bytes_present, missing = 42, bytes_expected, []
            reason = f"42 files match the manifest for {commit}"
        elif state == PARTIAL:
            files_present = 39
            bytes_present = int(bytes_expected * 0.93)
            missing = ["model-00040-of-00042.safetensors"]
            reason = "1 file(s) missing"
        else:
            files_present, bytes_present, missing = 0, 0, []
            reason = "no cache entry"
        rows.append(
            {
                "node": node,
                "state": state,
                "present": state == VERIFIED,
                "reason": reason,
                "revision": commit if state != ABSENT else None,
                "bytes_present": bytes_present,
                "bytes_expected": bytes_expected if state != ABSENT else 0,
                "files_present": files_present,
                "files_expected": 42 if state != ABSENT else 0,
                "missing": missing,
                "missing_count": len(missing),
                "verified_at": _now() if state == VERIFIED else None,
                "error": None,
            }
        )
    return {
        "model": model_id,
        "revision": commit,
        "local": entry is not None,
        "local_state": VERIFIED if entry is not None else ABSENT,
        "local_report": {
            "state": VERIFIED if entry is not None else ABSENT,
            "revision": commit if entry is not None else None,
            "evidence": "manifest" if entry is not None else "none",
            # The byte counts the real verifier reports. Without them the
            # pre-flight's VRAM check has no weight figure and can only ever
            # say "the weights have not been measured on this node" in
            # simulation, which is the one answer that teaches nobody anything.
            "bytes_expected": bytes_expected,
            "bytes_present": bytes_expected,
        },
        "nodes": rows,
    }


def verify_local(
    model_id: str,
    revision: str | None = None,
    deep: bool = False,
    use_cli: bool = False,
) -> dict[str, Any]:
    entry = get_model(model_id)
    if entry is None:
        return {"state": ABSENT, "revision": None, "evidence": "none", "reason": ""}
    if use_cli:
        return {
            "state": VERIFIED,
            "revision": revision or _revision_of(model_id),
            "evidence": "hashes",
            "reason": "42 files match the manifest",
            "bytes_expected": int(entry.get("size_bytes") or 0),
            "bytes_present": int(entry.get("size_bytes") or 0),
            "hub_cli": {"state": VERIFIED, "reason": "simulated hf cache verify"},
        }
    return {
        "state": VERIFIED,
        "revision": revision or _revision_of(model_id),
        "evidence": "manifest",
        "reason": "42 files match the manifest",
        "bytes_expected": int(entry.get("size_bytes") or 0),
        "bytes_present": int(entry.get("size_bytes") or 0),
    }


def worker_env(env: dict[str, str] | None = None) -> dict[str, str]:
    return _worker_env(env)


# ── Deletion ─────────────────────────────────────────────────────────────────


def delete_model(
    model_id: str,
    nodes: list[str] | None = None,
    revision: str | None = None,
    services: Any | None = None,
) -> dict[str, Any]:
    from spark_pulse.tools import repo_locks

    with repo_locks.exclusive_for_deletion(model_id):
        return _delete_model(model_id, nodes)


def _delete_model(model_id: str, nodes: list[str] | None) -> dict[str, Any]:
    entry = get_model(model_id)
    if entry is None:
        raise ValueError(f"Model not in local cache: {model_id}")
    _deleted.add(model_id)
    result = {
        "deleted": model_id,
        "path": entry.get("repo_path"),
        "freed_bytes": entry.get("size_bytes", 0),
        # One row per node asked, as the real one answers: the control node
        # first, then whatever was named.
        "nodes": [
            {"node": address, "removed": True, "freed_bytes": 0, "error": None}
            for address in ["", *(nodes or [])]
        ],
    }
    publish_event(EVENT_DELETED, model_id, result)
    return result


# ── Narrowing ────────────────────────────────────────────────────────────────

#: What a simulated narrowing left: model -> the patterns its copies were cut
#: down to. A second narrowing to the same patterns then changes nothing, as
#: the real one finds the filter on each copy's marker.
_narrowed: dict[str, list[str]] = {}

#: The share of a simulated model that narrowing frees: the engines this is
#: for keep the small files and one shard of a pack.
_NARROW_FREES = 0.95


def narrow_model(
    model_id: str,
    patterns: list[str],
    nodes: list[str] | None = None,
    revision: str | None = None,
    ssh_user: str | None = None,
    services: Any | None = None,
    proceed: Any = None,
    notify: Any = None,
) -> dict[str, Any]:
    """Simulated narrowing, in the real function's shape: a row per copy."""
    patterns = [str(p) for p in patterns or [] if str(p).strip()]
    entry = get_model(model_id)
    targets = ["", *dict.fromkeys(str(n) for n in nodes or [] if n)]

    def _row(node: str, state: str, reason: str = "", freed: int = 0) -> dict:
        return {
            "node": node,
            "state": state,
            "reason": reason,
            "freed_bytes": freed,
            "files_removed": 40 if freed else 0,
        }

    result: dict[str, Any] = {
        "model": model_id,
        "revision": _revision_of(model_id) if entry is not None else None,
        "patterns": patterns,
        "copies": [],
        "freed_bytes": 0,
    }
    if entry is None or not patterns:
        why = "no patterns were given" if entry else "the control node holds no copy"
        result["copies"] = [_row(node, NARROW_SKIPPED, why) for node in targets]
        return result
    if sorted(_narrowed.get(model_id) or []) == sorted(patterns):
        result["copies"] = [_row(node, NARROW_UNCHANGED) for node in targets]
        return result
    freed = int(int(entry.get("size_bytes") or 0) * _NARROW_FREES)
    for node in targets:
        reason = proceed() if proceed is not None else None
        if reason:
            result["copies"].append(_row(node, NARROW_SKIPPED, reason))
            continue
        row = _row(node, NARROW_NARROWED, freed=freed)
        if notify is not None:
            notify("started", dict(row, bytes_expected=freed))
            notify("finished", dict(row))
        result["copies"].append(row)
    if all(r["state"] == NARROW_NARROWED for r in result["copies"]):
        _narrowed[model_id] = list(patterns)
    result["freed_bytes"] = sum(r["freed_bytes"] for r in result["copies"])
    return result


def narrowed_to(model_id: str) -> list[str] | None:
    """The patterns a simulated narrowing cut the model down to, if any."""
    patterns = _narrowed.get(model_id)
    return list(patterns) if patterns else None


def narrow_pending(
    model_id: str,
    patterns: list[str],
    revision: str | None = None,
) -> dict[str, Any]:
    """What a simulated narrowing would still delete from the copy here."""
    patterns = [str(p) for p in patterns or [] if str(p).strip()]
    entry = get_model(model_id)
    if entry is None or not patterns:
        return {"pending": True, "bytes": None}
    if sorted(_narrowed.get(model_id) or []) == sorted(patterns):
        return {"pending": False, "bytes": 0}
    size = int(entry.get("size_bytes") or 0)
    return {"pending": True, "bytes": int(size * _NARROW_FREES) or None}
