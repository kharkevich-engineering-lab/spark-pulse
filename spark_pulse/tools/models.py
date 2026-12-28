"""Model catalogue, download jobs and node distribution.

Independent of recipes: a model is anything present in the HuggingFace hub
cache (``$HF_HOME/hub``) or under a configured ``local_path`` source.  Recipes
are only consulted to annotate which of them reference a given model.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from spark_pulse.agent.errors import agent_too_old
from spark_pulse.agent.leadership import LeadershipError
from spark_pulse.config import config, source_token_problem
from spark_pulse.tools import hub_cache
from spark_pulse.tools.events import DeploymentEvent, EventType
from spark_pulse.tools.ssh import (
    OpenSSHClient,
    SSHClient,
    SSHError,
    known_hosts_path,
)

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

TERMINAL_STATES = ("completed", "failed", "cancelled")

EVENT_QUEUED = EventType.MODEL_DOWNLOAD_QUEUED
EVENT_STARTED = EventType.MODEL_DOWNLOAD_STARTED
EVENT_PROGRESS = EventType.MODEL_DOWNLOAD_PROGRESS
EVENT_COMPLETED = EventType.MODEL_DOWNLOAD_COMPLETED
EVENT_FAILED = EventType.MODEL_DOWNLOAD_FAILED
EVENT_CANCELLED = EventType.MODEL_DOWNLOAD_CANCELLED
EVENT_DELETED = EventType.MODEL_DELETED

EVENT_REPLICATION_STARTED = EventType.MODEL_REPLICATION_STARTED
EVENT_REPLICATION_PROGRESS = EventType.MODEL_REPLICATION_PROGRESS
EVENT_REPLICATION_VERIFIED = EventType.MODEL_REPLICATION_VERIFIED
EVENT_REPLICATION_FAILED = EventType.MODEL_REPLICATION_FAILED
EVENT_REPLICATION_PULL_FAILED = EventType.MODEL_REPLICATION_PULL_FAILED

_PROGRESS_INTERVAL = 1.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Event publishing ─────────────────────────────────────────────────────────
#
# Download jobs run on worker threads while the shared EventBroadcaster in
# ``sse.py`` is asyncio-based.  The ``/sse/models`` generator registers the
# running loop here when a client connects; publishes from worker threads are
# then marshalled onto that loop.  With no listener there is nothing to deliver,
# so a missing loop is not an error.

_loop: asyncio.AbstractEventLoop | None = None


def register_event_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    """Record the loop that SSE consumers run on (called from sse.py)."""
    global _loop
    _loop = loop


def publish_event(
    event_type: EventType, resource: str, metadata: dict[str, Any]
) -> None:
    """Emit a model event on the shared broadcaster from any thread."""
    from spark_pulse.sse import _get_event_broadcaster

    event = DeploymentEvent(
        event_type=event_type,
        resource=resource,
        resource_type="model",
        message=event_type.value,
        metadata=metadata,
    )
    broadcaster = _get_event_broadcaster()
    loop = _loop
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None:
        running.create_task(broadcaster.emit(event))
        return
    if loop is not None and loop.is_running():
        asyncio.run_coroutine_threadsafe(broadcaster.emit(event), loop)


# ── Sources ──────────────────────────────────────────────────────────────────

DEFAULT_SOURCES: list[dict[str, Any]] = [
    {
        "name": "hf",
        "type": "hf_hub",
        "endpoint": "https://huggingface.co",
        "token_secret": "hf_token",
    }
]


def list_sources() -> list[dict[str, Any]]:
    """Return the configured model sources (defaults to the public HF hub)."""
    sources = config.model_sources
    if not sources:
        return [dict(s) for s in DEFAULT_SOURCES]
    return [dict(s) for s in sources]


def save_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and persist the model source list."""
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
    config.update(model_sources=cleaned)
    return cleaned


def get_source(name: str | None) -> dict[str, Any]:
    """Return the named source, or the first configured one when name is empty."""
    sources = list_sources()
    if not name:
        return sources[0]
    for s in sources:
        if s.get("name") == name:
            return s
    raise ValueError(f"Unknown model source: {name}")


def _source_token(source: dict[str, Any]) -> str:
    """Resolve the token for a source from the secrets store."""
    key = source.get("token_secret") or ""
    if not key:
        return ""
    problem = source_token_problem(key, str(source.get("endpoint") or ""))
    if problem:
        # A list saved before the check, or edited by hand.
        logger.warning(
            "model source %r is asked without a token: %s", source.get("name"), problem
        )
        return ""
    return config.hf_token if key == "hf_token" else config.stored_secret(key)


# ── Catalogue ────────────────────────────────────────────────────────────────


def hf_home() -> Path:
    """Return the effective HF_HOME directory."""
    return Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface")


def hub_dir() -> Path:
    """Return the HuggingFace hub cache directory."""
    return hf_home() / "hub"


def _facts_of(node: str | None) -> Any:
    """What the node's agent reported about itself, or ``None`` when unknown."""
    if not node:
        return None
    from spark_pulse import tools

    try:
        # registry-all: looks up a node a path was already addressed to
        records = tools.node_registry.list_nodes()
        record = next((r for r in records if node in (r.id, r.address)), None)
        return tools.node_facts.facts_for(record.id if record else node)
    except Exception:  # noqa: BLE001 — never asked is unknown
        return None


def _agent_lacks_tilde(node: str | None) -> bool:
    """Whether ``node``'s connected agent is one that cannot expand ``~/``.

    An agent that has reported its facts without the ``tilde_paths`` capability
    would take ``~/…`` literally. A node nothing is known about is not judged.
    """
    from spark_pulse.tools import download_target

    facts = _facts_of(node)
    if facts is None:
        return False
    return download_target.CAP_TILDE_PATHS not in list(
        getattr(facts, "capabilities", None) or []
    )


def node_repo_dir(model_id: str, node: str | None = None) -> str:
    """Where a node's copy of ``model_id`` lives, as it is told to the node.

    ``~/…`` when the control plane's hub cache is under its own home, so the
    node expands it against *its* home (the control plane cannot know a peer's);
    otherwise the same absolute path, which is what a control plane that shares
    its users' layout has always sent. A node whose agent lacks the
    ``tilde_paths`` capability is given the absolute path.
    """
    repo = local_repo_path(model_id)
    # The agent refuses anything but `hub/models--*`; build nothing else.
    if repo.parent.name != "hub" or not repo.name.startswith("models--"):
        raise ValueError(f"{repo} is not a models--* entry directly inside a hub")
    if _agent_lacks_tilde(node):
        return str(repo)
    try:
        return "~/" + repo.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(repo)


_MANIFEST_STORE = Path.home() / ".config" / "spark-pulse" / "model-manifests"


def manifest_store() -> Path:
    """Where the control plane keeps the manifests of models it did not download.

    A model downloaded onto a node leaves nothing in this machine's hub cache,
    but the control plane is the verifier: it holds the hub's file list for the
    revision (``trees/<rev>.json``), the ref and the completion marker, in the
    same layout a cache entry has, so ``hub_cache`` reads them unchanged.
    """
    return _MANIFEST_STORE


#: ``org/name`` -> ``models--org--name``.  Defined once, in the standalone
#: layout module, because the node-side verifier needs it without importing
#: spark_pulse.
repo_dir_name = hub_cache.repo_dir_name


def _model_id_from_dir(dirname: str) -> str:
    return dirname[len("models--") :].replace("--", "/")


def _dir_stats(path: Path) -> tuple[int, float]:
    """Return (total size in bytes, latest mtime) for a directory tree.

    Symlinked blobs (the normal HF cache layout) are counted once via their
    resolved target so a snapshot reports its true on-disk size.
    """
    total = 0
    latest = 0.0
    seen: set[tuple[int, int]] = set()
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                fp = Path(root) / name
                try:
                    st = fp.stat()
                except OSError:
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                total += st.st_size
                latest = max(latest, st.st_mtime)
    except OSError:
        pass
    return total, latest


#: A GGUF file's quantisation as the file name carries it, by the convention
#: llama.cpp's own converter and every GGUF publisher follow: the last
#: ``-`` or ``.`` separated token before ``.gguf`` that names a type
#: (``q8_0``, ``Q4_K_M``, ``IQ2_XXS``, ``f16``, ``bf16``, PrismML's ``PQ2_0``).
_GGUF_QUANT = re.compile(
    r"(?:^|[-_.])((?:i?q\d+(?:_[a-z0-9]+)*)|(?:p?t?q\d+_\d+)|bf16|fp16|f16|fp32|f32)$",
    re.IGNORECASE,
)


def gguf_quant(filename: str) -> str:
    """The quantisation a GGUF file's name declares, lowercased, or ``""``. Pure."""
    stem = filename[:-5] if filename.lower().endswith(".gguf") else filename
    # A split file (`…-q8_0-00001-of-00003.gguf`) names its type before the part.
    stem = re.sub(r"-\d{5}-of-\d{5}$", "", stem)
    match = _GGUF_QUANT.search(stem)
    return match.group(1).lower() if match else ""


def _gguf_summary(snapshot: Path) -> list[dict[str, Any]]:
    """Every GGUF in a snapshot, with the quantisation its name declares.

    A GGUF repository has no ``config.json`` — the precision lives in each
    file — so without this the catalogue showed "—" for a repo holding nine
    quantisations. Sizes follow the snapshot's links into ``blobs/``; a
    split file's parts are one entry.
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        files = sorted(snapshot.rglob("*.gguf"))
    except OSError:
        return []
    for path in files:
        name = path.name
        if "mmproj" in name.lower():
            continue  # a vision projector, not a model quantisation
        key = re.sub(r"-\d{5}-of-\d{5}(?=\.gguf$)", "", name)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        entry = out.setdefault(
            key, {"file": key, "quant": gguf_quant(name), "size_bytes": 0}
        )
        entry["size_bytes"] += size
    return list(out.values())


def _config_summary(snapshot: Path) -> dict[str, Any] | None:
    """Extract the interesting bits of a model's ``config.json``."""
    cfg_file = snapshot / "config.json"
    if not cfg_file.is_file():
        return None
    try:
        with open(cfg_file) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    quant = data.get("quantization_config")
    # A model that reads pictures keeps its language half in ``text_config``.
    text = data.get("text_config")
    text = text if isinstance(text, dict) else {}

    def shape(key: str) -> Any:
        value = data.get(key)
        return text.get(key) if value is None else value

    return {
        "architectures": data.get("architectures") or [],
        "model_type": data.get("model_type"),
        "torch_dtype": shape("torch_dtype"),
        # Reads pictures as well as text: a chat model whose class does not say so.
        "vision": isinstance(data.get("vision_config"), dict),
        "quantization": sorted(quant.keys()) if isinstance(quant, dict) else [],
        "quantization_method": (
            quant.get("quant_method") if isinstance(quant, dict) else None
        ),
        # The attention shape, for the KV-cache half of the VRAM estimate.
        # Carried verbatim rather than interpreted: what these fields *mean*
        # is `tools.vram`'s business, and a catalogue that decided which
        # attention layout a model used would have to be edited every time a
        # new one appeared. Absent keys stay absent; the estimator reports an
        # unknown rather than defaulting.
        "num_hidden_layers": shape("num_hidden_layers"),
        "num_attention_heads": shape("num_attention_heads"),
        "num_key_value_heads": shape("num_key_value_heads"),
        "hidden_size": shape("hidden_size"),
        "head_dim": shape("head_dim"),
        "kv_lora_rank": shape("kv_lora_rank"),
        "qk_rope_head_dim": shape("qk_rope_head_dim"),
        "max_position_embeddings": shape("max_position_embeddings"),
    }


def kind_from_files(
    config: dict[str, Any] | None, pipeline: str = "", embeds: bool = False
) -> str | None:
    """What a model's own files say it serves, or ``None``. Pure.

    ``pipeline`` is the class a diffusers ``model_index.json`` names, ``embeds``
    whether the snapshot is laid out for sentence-transformers. An embedding
    model is often the same ``…ForCausalLM`` as a chat model, so its layout is
    read before its architecture. What none of this settles is ``None``: a
    guess shown as a fact is worse than a dash.
    """
    if pipeline:
        video = ("video", "wan", "ltx", "mochi")
        return "video" if any(w in pipeline.lower() for w in video) else "image"
    if embeds:
        return "embedding"
    for name in (config or {}).get("architectures") or []:
        arch = str(name)
        if "Whisper" in arch or "ASR" in arch:
            return "transcription"
        if "TTS" in arch:
            return "speech"
        if arch.endswith("ForCausalLM"):
            return "chat"
        if arch.endswith("ForConditionalGeneration") and (config or {}).get("vision"):
            return "chat"
    return None


def _kind_of_snapshot(snapshot: Path, config: dict[str, Any] | None) -> str | None:
    pipeline = ""
    try:
        with open(snapshot / "model_index.json") as f:
            index = json.load(f)
        if isinstance(index, dict):
            pipeline = str(index.get("_class_name") or "")
    except (OSError, ValueError):
        pass
    embeds = (snapshot / "config_sentence_transformers.json").is_file()
    return kind_from_files(config, pipeline, embeds)


def serves_by_model(recipes: list[dict[str, Any]] | None) -> dict[str, str]:
    """Map model id -> what the first recipe that names it serves. Pure."""
    from spark_pulse.tools.recipe_schema import serves_of

    out: dict[str, str] = {}
    for recipe in recipes or []:
        model = str(recipe.get("model") or "").strip().lower()
        if model and model != "unknown":
            out.setdefault(model, serves_of(recipe))
    return out


def _recipe_serves() -> dict[str, str]:
    try:
        from spark_pulse import tools

        return serves_by_model(tools.recipes.list_recipes())
    except Exception:
        return {}


def _recipe_index() -> dict[str, list[str]]:
    """Map model id -> list of recipe ids referencing it."""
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


def _revisions(repo_path: Path) -> list[dict[str, Any]]:
    """List snapshot revisions of a cached repo, newest first."""
    snapshots = repo_path / "snapshots"
    if not snapshots.is_dir():
        return []
    refs: dict[str, list[str]] = {}
    refs_dir = repo_path / "refs"
    if refs_dir.is_dir():
        for ref in refs_dir.iterdir():
            if ref.is_file():
                try:
                    refs.setdefault(ref.read_text().strip(), []).append(ref.name)
                except OSError:
                    pass
    out: list[dict[str, Any]] = []
    for snap in sorted(snapshots.iterdir()):
        if not snap.is_dir():
            continue
        size, mtime = _dir_stats(snap)
        out.append(
            {
                "revision": snap.name,
                "path": str(snap),
                "size_bytes": size,
                "last_modified": (
                    datetime.fromtimestamp(mtime, timezone.utc).isoformat()
                    if mtime
                    else None
                ),
                "refs": sorted(refs.get(snap.name, [])),
                "config": _config_summary(snap),
                "gguf": _gguf_summary(snap),
            }
        )
    out.sort(key=lambda r: r.get("last_modified") or "", reverse=True)
    return out


def _local_source_models(source: dict[str, Any]) -> list[dict[str, Any]]:
    """List directories containing a config.json under a local_path source."""
    root = Path(os.path.expanduser(str(source.get("path", ""))))
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    candidates: list[Path] = []
    if (root / "config.json").is_file():
        candidates.append(root)
    else:
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "config.json").is_file():
                candidates.append(child)
            elif child.is_dir():
                for grandchild in sorted(child.iterdir()):
                    if grandchild.is_dir() and (grandchild / "config.json").is_file():
                        candidates.append(grandchild)
    for path in candidates:
        size, mtime = _dir_stats(path)
        model_id = str(path.relative_to(root)) if path != root else path.name
        out.append(
            {
                "id": model_id,
                "source": source.get("name"),
                "source_type": "local_path",
                "path": str(path),
                "revision": None,
                "revisions": [],
                "size_bytes": size,
                "last_modified": (
                    datetime.fromtimestamp(mtime, timezone.utc).isoformat()
                    if mtime
                    else None
                ),
                "config": _config_summary(path),
                "referenced_by": [],
            }
        )
    return out


def list_models() -> list[dict[str, Any]]:
    """Return the model catalogue: HF cache entries plus local_path sources."""
    index = _recipe_index()
    serves = _recipe_serves()
    out: list[dict[str, Any]] = []
    hub = hub_dir()
    if hub.is_dir():
        for repo in sorted(hub.iterdir()):
            if not repo.is_dir() or not repo.name.startswith("models--"):
                continue
            model_id = _model_id_from_dir(repo.name)
            revisions = _revisions(repo)
            size, mtime = _dir_stats(repo)
            primary = revisions[0] if revisions else None
            kind = serves.get(model_id.lower())
            if kind is None and primary:
                kind = _kind_of_snapshot(Path(primary["path"]), primary["config"])
            out.append(
                {
                    "id": model_id,
                    "source": "hf",
                    "source_type": "hf_cache",
                    "path": primary["path"] if primary else str(repo),
                    "repo_path": str(repo),
                    "revision": primary["revision"] if primary else None,
                    "revisions": revisions,
                    "size_bytes": size,
                    "last_modified": (
                        datetime.fromtimestamp(mtime, timezone.utc).isoformat()
                        if mtime
                        else None
                    ),
                    "config": primary["config"] if primary else None,
                    "gguf": primary["gguf"] if primary else [],
                    # What a recipe says it serves, else what its files say.
                    "serves": kind,
                    "referenced_by": index.get(model_id.lower(), []),
                }
            )
    for source in list_sources():
        if source.get("type") == "local_path":
            for entry in _local_source_models(source):
                key = str(entry["id"]).lower()
                entry["referenced_by"] = index.get(key, [])
                entry["serves"] = serves.get(key) or _kind_of_snapshot(
                    Path(entry["path"]), entry["config"]
                )
                out.append(entry)
    out.sort(key=lambda m: str(m["id"]).lower())
    return out


def get_model(model_id: str) -> dict[str, Any] | None:
    """Return a single catalogue entry, or None."""
    for entry in list_models():
        if entry["id"] == model_id:
            return entry
    return None


# ── Download jobs ────────────────────────────────────────────────────────────

_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()
_cancelled: set[str] = set()


#: Called once per download job when it reaches a terminal state.
#:
#: A hook and not an event subscription, deliberately. The event stream is
#: async — ``publish_event`` hands work to an ``asyncio`` loop for SSE
#: subscribers — while a download runs on a plain daemon thread, and something
#: that must act on completion (deploy the thing that was waiting for it)
#: cannot be left to whether a loop is registered and running. This fires on
#: the download thread, synchronously, whether or not anybody is watching.
_finish_hooks: list[Callable[[dict[str, Any]], None]] = []

#: Jobs whose hooks have already run. Several code paths can publish the same
#: terminal state for one job — a queued job cancelled by the API is settled
#: by ``cancel_download`` and again by the thread that picks it up — and a
#: hook that starts a deployment must not run twice.
_notified: set[str] = set()


def add_finish_listener(hook: Callable[[dict[str, Any]], None]) -> None:
    """Register ``hook`` to be called when any download job finishes."""
    if hook not in _finish_hooks:
        _finish_hooks.append(hook)


def remove_finish_listener(hook: Callable[[dict[str, Any]], None]) -> None:
    """Unregister a hook added with :func:`add_finish_listener`."""
    if hook in _finish_hooks:
        _finish_hooks.remove(hook)


def _notify_finished(job: dict[str, Any]) -> None:
    job_id = str(job.get("id") or "")
    if not job_id:
        return
    with _jobs_lock:
        if job_id in _notified:
            return
        _notified.add(job_id)
    for hook in list(_finish_hooks):
        try:
            hook(dict(job))
        except Exception:  # noqa: BLE001 — a bad listener must not lose the job
            logger.exception("download finish listener failed for job %s", job_id)


def _publish_job(event: EventType, job: dict[str, Any]) -> None:
    publish_event(event, str(job.get("id", "")), dict(job))
    if job.get("status") in TERMINAL_STATES:
        _notify_finished(job)


def _set_job(job_id: str, **fields: Any) -> dict[str, Any] | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return None
        job.update(fields)
        return dict(job)


def expired_job_ids(
    jobs: dict[str, dict[str, Any]], now: datetime | None = None
) -> list[str]:
    """The finished jobs in ``jobs`` older than ``job_retention_days``.

    The same retention as a finished run's record, because a download is the
    same kind of history. A job that is not finished is never expired, and
    neither is one whose finish time cannot be read: unknown is not old.
    """
    days = config.job_retention_days
    if days <= 0:
        return []
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    expired = []
    for job_id, job in jobs.items():
        if job.get("status") not in TERMINAL_STATES:
            continue
        try:
            finished = datetime.fromisoformat(str(job.get("finished_at") or ""))
        except ValueError:
            continue
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=timezone.utc)
        if finished < cutoff:
            expired.append(job_id)
    return expired


def prune_finished_downloads(now: datetime | None = None) -> int:
    """Forget the download jobs that finished longer ago than the retention.

    Called wherever the table is read or grown, so a control plane that runs for
    months does not keep every download it ever made. Returns how many went.
    """
    with _jobs_lock:
        stale = expired_job_ids(_jobs, now)
        for job_id in stale:
            _jobs.pop(job_id, None)
            _notified.discard(job_id)
            _cancelled.discard(job_id)
    return len(stale)


def list_downloads() -> list[dict[str, Any]]:
    """Return all known download jobs, newest first."""
    prune_finished_downloads()
    with _jobs_lock:
        jobs = [dict(j) for j in _jobs.values()]
    jobs.sort(key=lambda j: j.get("created_at") or "", reverse=True)
    return jobs


def get_download(job_id: str) -> dict[str, Any] | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def _plan_files(
    model: str,
    source: dict[str, Any],
    revision: str | None = None,
    allow_patterns: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The job's own file set: what the hub lists, narrowed by the patterns.

    This is the difference between a download that can be stopped and one that
    cannot. With a plan the worker fetches one file at a time and looks at the
    cancel flag between them; without one it falls back to a single
    ``snapshot_download`` that runs to completion whatever is asked of it.

    It is also what ``bytes_done`` is counted against. The whole cache entry is
    not this job's business — blobs a wider, earlier download left behind live
    in the same directory, which is how a 7.2 GB filtered download came to
    report 10.3 GB done.

    Empty when the hub will not answer; the caller then takes the fallback.
    ``fnmatch`` on the repo-relative path is the same rule
    ``huggingface_hub`` filters ``allow_patterns`` by.
    """
    try:
        from fnmatch import fnmatch

        from huggingface_hub import HfApi

        api = HfApi(
            endpoint=source.get("endpoint") or None, token=_source_token(source) or None
        )
        info = api.model_info(model, revision=revision, files_metadata=True)
        plan: list[dict[str, Any]] = []
        for sibling in getattr(info, "siblings", None) or []:
            name = getattr(sibling, "rfilename", "")
            if not name:
                continue
            if allow_patterns and not any(fnmatch(name, p) for p in allow_patterns):
                continue
            lfs = getattr(sibling, "lfs", None)
            plan.append(
                {
                    "path": name,
                    "size": int(getattr(sibling, "size", None) or 0),
                    "sha256": str(getattr(lfs, "sha256", "") or ""),
                    "git_sha1": str(getattr(sibling, "blob_id", "") or ""),
                }
            )
        return plan
    except Exception:
        return []


class ManifestError(RuntimeError):
    """The control plane could not fetch the revision's file list from the Hub.

    A node download is planned from the manifest, and the node verifies every
    file against it, so a control plane that cannot fetch it fails the job with
    this reason rather than sending a node to fetch what nothing can vouch for.
    """


def _hub_manifest(
    model: str,
    source: dict[str, Any],
    revision: str | None,
    allow_patterns: list[str] | None,
) -> dict[str, Any]:
    """The hub's file list for one revision, strictly: a failure raises.

    ``plan`` is what the node is sent (the list narrowed by ``allow_patterns``,
    each with the hash that vouches for it); ``trees`` is the whole revision in
    the shape ``huggingface_hub``'s own tree cache writes, which is what
    ``hub_cache`` reads back to verify what landed.
    """
    from fnmatch import fnmatch

    try:
        from huggingface_hub import HfApi

        api = HfApi(
            endpoint=source.get("endpoint") or None,
            token=_source_token(source) or None,
        )
        info = api.model_info(model, revision=revision, files_metadata=True)
    except Exception as exc:  # noqa: BLE001 — the reason is the answer
        raise ManifestError(
            f"the control plane could not fetch the file list for {model} "
            f"from the Hub: {_scrub(str(exc) or type(exc).__name__, source)}"
        ) from exc
    commit = str(getattr(info, "sha", "") or "")
    if not hub_cache.is_commit_hash(commit):
        raise ManifestError(
            f"the Hub did not name a commit for {model} (got {commit!r}), "
            "so there is no revision to download"
        )
    files: dict[str, dict[str, Any]] = {}
    plan: list[dict[str, Any]] = []
    for sibling in getattr(info, "siblings", None) or []:
        name = getattr(sibling, "rfilename", "")
        if not name:
            continue
        size = int(getattr(sibling, "size", None) or 0)
        blob_id = str(getattr(sibling, "blob_id", "") or "")
        lfs = getattr(sibling, "lfs", None)
        sha256 = str(getattr(lfs, "sha256", "") or "")
        if not sha256 and not blob_id:
            raise ManifestError(
                f"the Hub lists {name} with no hash, so nothing could vouch "
                "for its bytes"
            )
        entry: dict[str, Any] = {"size": size, "blob_id": blob_id}
        if sha256:
            entry["lfs_sha256"] = sha256
            entry["lfs_size"] = int(getattr(lfs, "size", None) or size)
        files[name] = entry
        if allow_patterns and not any(fnmatch(name, p) for p in allow_patterns):
            continue
        plan.append({"path": name, "size": size, "sha256": sha256, "git_sha1": blob_id})
    if not plan:
        raise ManifestError(
            f"no file of {model} at {commit[:12]} matches "
            f"{', '.join(allow_patterns or []) or 'the request'}"
        )
    return {
        "commit": commit,
        "plan": plan,
        "trees": {
            "format_version": hub_cache.TREE_CACHE_FORMAT_VERSION,
            "files": {path: files[path] for path in sorted(files)},
        },
    }


def _scrub(text: str, source: dict[str, Any]) -> str:
    """``text`` with this source's token taken out."""
    token = _source_token(source)
    if token and len(token) >= 4:
        return text.replace(token, "[REDACTED]")
    return text


def _plan_bytes(plan: list[dict[str, Any]]) -> int:
    return sum(int(entry.get("size") or 0) for entry in plan)


def estimate_size(
    model: str,
    source: dict[str, Any],
    revision: str | None = None,
    allow_patterns: list[str] | None = None,
) -> int:
    """Best-effort total download size from the hub API. 0 when unknown."""
    return _plan_bytes(_plan_files(model, source, revision, allow_patterns))


#: The index of a sharded model is a few hundred KB at most; a bigger answer is
#: not one, and the read is bounded in time like the listing is.
_INDEX_MAX_BYTES = 8 * 1024 * 1024
_INDEX_TIMEOUT_SECONDS = 10.0


def weight_listing(
    model: str, source: dict[str, Any], revision: str | None = None
) -> dict[str, Any] | None:
    """A repository's files with their sizes, and the shards its own index names.

    Names and sizes only: nothing of the weights is fetched. When the
    repository carries ``model.safetensors.index.json`` that one small file is
    read for the shard names it lists. ``None`` when the hub will not answer.
    """
    files = _plan_files(model, source, revision, None)
    if not files:
        return None
    index: list[str] | None = None
    entry = next(
        (f for f in files if f["path"] == "model.safetensors.index.json"), None
    )
    if entry is not None and 0 < int(entry.get("size") or 0) <= _INDEX_MAX_BYTES:
        try:
            import json
            import tempfile

            from huggingface_hub import hf_hub_download

            # Read into a directory of its own, removed afterwards: a planning
            # question must leave nothing in the hub cache, where an entry for
            # the repository would read as a model that is downloaded.
            with tempfile.TemporaryDirectory(prefix="spark-pulse-index-") as scratch:
                path = hf_hub_download(
                    model,
                    "model.safetensors.index.json",
                    revision=revision,
                    endpoint=source.get("endpoint") or None,
                    token=_source_token(source) or None,
                    cache_dir=scratch,
                    etag_timeout=_INDEX_TIMEOUT_SECONDS,
                )
                with open(path, encoding="utf-8") as fh:
                    weight_map = json.load(fh).get("weight_map") or {}
            index = sorted({str(v) for v in weight_map.values()})
        except Exception:  # noqa: BLE001 — without the index the root shards are read
            index = None
    return {
        "files": [{"path": f["path"], "size": f["size"]} for f in files],
        "index": index,
    }


def check_disk_space(estimated_bytes: int, target: Path | None = None) -> None:
    """Raise ValueError when free space is below the estimated download size."""
    if estimated_bytes <= 0:
        return
    path = target or hub_dir()
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(str(probe)).free
    except OSError:
        return
    if free < estimated_bytes:
        raise ValueError(
            f"Not enough free disk space: {free / 1e9:.1f} GB available, "
            f"{estimated_bytes / 1e9:.1f} GB required at {path}"
        )


#: A job in one of these has not finished and is still writing to the cache.
_ACTIVE_DOWNLOAD_STATES = ("queued", "running")


def _active_download_for(
    model: str, target: Any | None = None
) -> dict[str, Any] | None:
    """An unfinished job for this model on this target, whatever it fetches.

    Keyed on the model and where it lands, because together they decide *which
    cache entry is being written*: one ``models--org--name`` directory, one set
    of ``.locks``, one blob store, on one machine. Two jobs there are not two
    downloads whatever revision or mirror they name; two jobs for one model on
    *different* machines (the control node and a node, or each node of a run)
    write different caches and are each their own. With no ``target`` any job
    for the model counts.
    """
    with _jobs_lock:
        for job in _jobs.values():
            if (
                job.get("status") in _ACTIVE_DOWNLOAD_STATES
                and job.get("model") == model
                and (target is None or _same_target(job, target))
            ):
                return dict(job)
    return None


def _active_downloads_for(model: str) -> list[dict[str, Any]]:
    """Every unfinished job for this model, on any target."""
    with _jobs_lock:
        return [
            dict(j)
            for j in _jobs.values()
            if j.get("status") in _ACTIVE_DOWNLOAD_STATES and j.get("model") == model
        ]


def _same_target(job: dict[str, Any], target: Any) -> bool:
    """Whether a job runs where ``target`` says: same kind, same node id."""
    return (job.get("target") or "control") == target.kind and (
        job.get("node") or ""
    ) == (target.node_id or "")


def _same_request(
    job: dict[str, Any],
    source: str | None,
    revision: str | None,
    allow_patterns: list[str] | None,
) -> bool:
    """Whether a running job is fetching exactly what is being asked for."""
    return (
        job.get("source") == source
        and (job.get("revision") or None) == (revision or None)
        and list(job.get("allow_patterns") or []) == list(allow_patterns or [])
    )


class DownloadInProgress(RuntimeError):
    """A *different* download of this model is already running.

    Handing back the running job when the request is identical is right: it is
    the same bytes into the same directory, and a deploy that offers to fetch a
    missing model has to be safe to retry. Handing it back when the caller
    asked for different files, a different revision or a different mirror is
    answering a question nobody asked — an operator who cancelled a 68 GB
    unfiltered download and started a filtered one would be handed the job they
    were trying to get away from. That is a 409, naming the job to cancel.
    """

    def __init__(self, job: dict[str, Any]):
        self.job = dict(job)
        super().__init__(
            f"{job.get('model')} is already downloading as job "
            f"{job.get('id')} on "
            f"{job.get('node_label') or job.get('node') or 'the control node'}; "
            "cancel it before starting a different download of the same model"
        )


def start_download(
    model: str,
    source: str | None = None,
    revision: str | None = None,
    allow_patterns: list[str] | None = None,
    node: str | None = None,
    deploy_node: str | None = None,
    target: Any | None = None,
) -> dict[str, Any]:
    """Queue a snapshot download and run it on a background thread.

    Where it runs is ``download_target.resolve``'s decision: this machine, as it
    always did, or a node through its own agent (``node``, ``models.download_on``
    or the ``auto`` rule; ``deploy_node`` is the run's rank-0 node, which the
    ``auto`` rule prefers when the control node cannot do it).
    """
    model = (model or "").strip()
    if not model:
        raise ValueError("model is required")
    src = get_source(source)
    if src.get("type") != "hf_hub":
        raise ValueError(
            f"Source '{src.get('name')}' is a local path — nothing to download"
        )

    from spark_pulse.tools import download_target

    # Already downloading? Looked up by the model *before* any target is
    # decided: a retry must get the running job back whatever the target would
    # resolve to now (the fleet's disk and reach move), and it costs no hub
    # call. Two jobs for one model on one machine are not two downloads: they
    # write into the same HuggingFace cache directory, so both fetch the same
    # files, both report the size of that shared directory as their own
    # progress, and cancelling one leaves the other running. A *different*
    # request, or a different node *named* by the caller, gets a refusal
    # instead: see ``DownloadInProgress``. A caller that hands in a ``target``
    # (the per-node jobs of a multi-node run) is matched on that target alone.
    if target is None:
        existing = _active_download_for(model)
        if existing is not None:
            if not _same_request(
                existing, src.get("name"), revision, allow_patterns
            ) or (node and not download_target.names_job(node, existing)):
                raise DownloadInProgress(existing)
            logger.info(
                "download of %s is already %s (job %s); returning it rather "
                "than starting a second",
                model,
                existing.get("status"),
                existing.get("id"),
            )
            return existing

    plan = _plan_files(model, src, revision, allow_patterns)
    estimated = _plan_bytes(plan)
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
    job: dict[str, Any] = {
        "id": job_id,
        "model": model,
        "source": src.get("name"),
        "endpoint": src.get("endpoint"),
        "revision": revision,
        "allow_patterns": allow_patterns or None,
        "status": "queued",
        "bytes_done": 0,
        "bytes_total": estimated,
        "files_total": len(plan),
        "current_file": None,
        "path": None,
        "error": None,
        # Where it runs: the control node, or a node's agent.
        "target": target.kind,
        "node": target.node_id or None,
        "node_label": target.label or None,
        "target_reason": target.reason,
        "created_at": _now(),
        "started_at": None,
        "finished_at": None,
    }
    # Looked again under the lock that inserts: the checks above and this
    # insert are separate acquisitions, and two requests that both passed them
    # would otherwise start two jobs writing one cache directory.
    prune_finished_downloads()
    with _jobs_lock:
        raced = next(
            (
                dict(other)
                for other in _jobs.values()
                if other.get("status") in _ACTIVE_DOWNLOAD_STATES
                and other.get("model") == model
                and _same_target(other, target)
            ),
            None,
        )
        if raced is None:
            _jobs[job_id] = job
            snapshot = dict(job)
    if raced is not None:
        if not _same_request(raced, src.get("name"), revision, allow_patterns):
            raise DownloadInProgress(raced)
        return raced
    _publish_job(EVENT_QUEUED, snapshot)

    # The plan travels as a thread argument rather than on the job: it is
    # thirty paths of bookkeeping, and the job is what every SSE frame and
    # every `/api/models/downloads` response carries.
    thread = threading.Thread(
        target=_run_node_download if target.is_node else _run_download,
        args=(job_id, src, target) if target.is_node else (job_id, src, plan),
        name=f"model-dl-{job_id}",
        daemon=True,
    )
    thread.start()
    return snapshot


def start_downloads(
    model: str,
    source: str | None = None,
    revision: str | None = None,
    allow_patterns: list[str] | None = None,
    node: str | None = None,
    run_nodes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The jobs that put a run's model where the run needs it.

    One job, except for a multi-node run under ``auto`` when the control node
    cannot take the download: nodes cannot copy to each other yet (#313), so
    each node that lacks the model gets a job of its own, and every target is
    checked for room before the first starts.
    """
    model = (model or "").strip()
    if not model:
        raise ValueError("model is required")
    src = get_source(source)
    if src.get("type") != "hf_hub":
        raise ValueError(
            f"Source '{src.get('name')}' is a local path — nothing to download"
        )
    from spark_pulse.tools import download_target

    # A retry gets the running jobs back before anything is asked of the hub
    # or the fleet. A different run of the same model asks only for what the
    # running jobs do not already cover (#392).
    running = _active_downloads_for(model)
    if running and not node:
        if not all(
            _same_request(j, src.get("name"), revision, allow_patterns) for j in running
        ):
            raise DownloadInProgress(running[0])
        if not run_nodes:
            return running
        lacking = download_target.nodes_lacking(model, run_nodes)
        if all(any(download_target.names_job(n, j) for j in running) for n in lacking):
            # Only jobs that name a node of this run: nothing lacking is no
            # jobs, so a run never waits on an unrelated download.
            return [
                j
                for j in running
                if any(download_target.names_job(n, j) for n in lacking)
            ]
        nodes = lacking
    else:
        nodes = download_target.nodes_lacking(model, run_nodes or [])
    needed = _plan_bytes(_plan_files(model, src, revision, allow_patterns))
    targets = download_target.resolve_run(
        mode=config.models_download_on,
        requested_node=node,
        needed_bytes=needed,
        run_nodes=nodes,
    )
    # A running job already fetching for a target is that target's job; only
    # the targets nobody is fetching for get a new one.
    jobs: list[dict[str, Any]] = []
    for target in targets:
        reused = next((j for j in running if _same_target(j, target)), None)
        if reused is not None and not _same_request(
            reused, src.get("name"), revision, allow_patterns
        ):
            raise DownloadInProgress(reused)
        jobs.append(
            reused
            if reused is not None
            else start_download(
                model,
                source=source,
                revision=revision,
                allow_patterns=allow_patterns,
                target=target,
            )
        )
    return jobs


class _DownloadCancelled(Exception):
    """The operator asked this job to stop, and the loop between files did."""


class _PlanProgress:
    """How much of *this job's* file set has landed.

    The whole-directory poll this replaces counted every byte in the cache
    entry, blobs a wider earlier download left behind included: cancel an
    unfiltered 68 GB job, start a filtered 7.2 GB one into the same directory,
    and the new job reports 10.3 GB of 7.2 GB done. Here nothing outside the
    plan is counted and no file counts for more than its own size, so
    ``bytes_done`` cannot pass ``bytes_total`` — including on a resume, where
    the bytes were already there when the job started.
    """

    def __init__(self, entries: list[dict[str, Any]]):
        self.entries = list(entries)
        self.total = _plan_bytes(self.entries)
        self._lock = threading.Lock()
        self._done = 0
        self._current = 0

    @property
    def done(self) -> int:
        with self._lock:
            return self._done

    def begin(self, expected: int) -> None:
        """A file is in flight, and it weighs this much in the plan."""
        with self._lock:
            self._current = max(0, expected)

    def finish(self, landed: int) -> None:
        with self._lock:
            self._done += max(0, landed)
            self._current = 0

    def bytes_done(self, repo_path: Path) -> int:
        """Finished files, plus what the file in flight has landed so far."""
        with self._lock:
            done, current = self._done, self._current
        if current:
            done += min(_incomplete_bytes(repo_path), current)
        return min(done, self.total) if self.total else done


def _incomplete_bytes(repo_path: Path) -> int:
    """The largest half-written blob under the entry, or 0.

    ``hf_hub_download`` writes into ``blobs/<hash>.incomplete`` and renames on
    success, so this is how far the file in flight has got — and, on a resume,
    what a cancelled job already fetched of it. The largest rather than the
    sum: a leftover from some earlier cancelled file is still sitting there,
    and counting both would report bytes twice.
    """
    try:
        return max(
            (
                path.stat().st_size
                for path in (repo_path / "blobs").glob("*.incomplete")
            ),
            default=0,
        )
    except OSError:
        return 0


def _progress_monitor(
    job_id: str,
    repo_path: Path,
    stop: threading.Event,
    plan: _PlanProgress | None = None,
) -> None:
    """Poll how far the job has got and publish progress events."""
    while not stop.wait(_PROGRESS_INTERVAL):
        if plan is not None:
            size = plan.bytes_done(repo_path)
        else:
            size, _ = _dir_stats(repo_path)
        job = _set_job(job_id, bytes_done=size)
        if job is None or job.get("status") != "running":
            return
        _publish_job(EVENT_PROGRESS, job)


def _download_error(exc: BaseException) -> str:
    """The job's ``error``, with the remedy when the cache is not ours.

    ``[Errno 13] Permission denied: …/.locks/models--…`` is what a download
    against a hub cache an engine container wrote as root looks like: Hugging
    Face cannot take its own lock. The errno alone sends the operator looking
    for a bug in the downloader. Naming the directory and the command is the
    difference between a report and an instruction.
    """
    message = str(exc) or type(exc).__name__
    errno_value = getattr(exc, "errno", None)
    if not isinstance(exc, PermissionError) and errno_value not in (
        errno.EACCES,
        errno.EPERM,
    ):
        return message
    hub = str(hub_dir())
    return (
        f"{message} — the Hugging Face cache at {hub} is not writable by the "
        f"user running spark-pulse, which is what an engine container that ran "
        f"as root leaves behind; {hub_cache.chown_remedy(hub)}"
    )


def _snapshot_root(local_file: str, rel_path: str) -> str:
    """``…/snapshots/<commit>`` from one file inside it and its repo path."""
    root = local_file
    for _ in range(rel_path.count("/") + 1):
        root = os.path.dirname(root)
    return root


def _landed(local_file: str, expected: int) -> int:
    """What this file adds to ``bytes_done``, never more than its own size."""
    try:
        actual = os.path.getsize(local_file)
    except OSError:  # pragma: no cover — the file was just written
        actual = expected
    return min(actual, expected) if expected else actual


def _download_plan(
    job_id: str,
    job: dict[str, Any],
    source: dict[str, Any],
    plan: _PlanProgress,
) -> str:
    """Fetch the job's files one at a time, stopping when asked to.

    ``snapshot_download`` is one blocking call with nowhere to put a cancel
    check: cancelling a 68 GB download did nothing at all — twenty requests
    over two minutes, and only restarting the control plane stopped it. One
    ``hf_hub_download`` per file gives the loop a place to look at the flag,
    between files, which is the granularity the bytes already have.

    Nothing is cleaned up on the way out. The interrupted file's
    ``blobs/<hash>.incomplete`` is exactly what the next job resumes from, and
    the files already fetched are real files somebody may still want.
    """
    from huggingface_hub import hf_hub_download

    token = _source_token(source) or None
    endpoint = source.get("endpoint") or None
    snapshot = ""
    for entry in plan.entries:
        if job_id in _cancelled:
            raise _DownloadCancelled(job_id)
        rel_path = str(entry.get("path") or "")
        expected = int(entry.get("size") or 0)
        plan.begin(expected)
        _set_job(job_id, current_file=rel_path)
        # ``endpoint`` is passed straight to the call rather than through the
        # ``HF_ENDPOINT`` environment variable: the variable is process-global
        # but downloads run on concurrent daemon threads, so two downloads
        # from different sources racing each other would clobber each other's
        # endpoint mid-flight.
        local_file = hf_hub_download(
            repo_id=job["model"],
            filename=rel_path,
            revision=job.get("revision") or None,
            cache_dir=str(hub_dir()),
            token=token,
            endpoint=endpoint,
        )
        plan.finish(_landed(local_file, expected))
        snapshot = snapshot or _snapshot_root(local_file, rel_path)
    if job_id in _cancelled:
        raise _DownloadCancelled(job_id)
    return snapshot or str(local_repo_path(job["model"]))


def _keep_hub_manifest(
    job: dict[str, Any], source: dict[str, Any], repo: str, commit: str
) -> None:
    """Put the revision's manifest into the entry a download just made.

    Files fetched one by one (:func:`_download_plan`) leave no
    ``trees/<commit>.json``; only ``snapshot_download`` writes it. Without it
    the copy to another node has no hashes to check against and goes over SSH,
    and a node's copy is never ``verified``. The bytes have landed, so a hub
    that does not answer now is a line in the log and not a failed download.
    """
    if hub_cache.read_manifest(repo, commit) is not None:
        return
    try:
        manifest = _hub_manifest(str(job["model"]), source, commit, None)
        _write_manifest(Path(repo), commit, manifest["trees"])
    except (ManifestError, OSError) as exc:
        logger.warning("could not keep the manifest of %s: %s", job["model"], exc)


def _record_download(
    job: dict[str, Any], snapshot_path: str, source: dict[str, Any]
) -> None:
    """Record a finished download beside the cache entry it made.

    The manifest always (:func:`_keep_hub_manifest`), the marker only for an
    ``allow_patterns`` download. The whole revision needs no marker:
    the manifest already says what should be there. A filtered one is a
    deliberate subset — one GGUF quantisation out of nine — and nothing on
    disk said so, so the verifier counted the eight nobody asked for as
    missing and called a finished download ``partial`` for ever after, which
    also made it unreplicable. The marker names the filter; ``hub_cache``
    reads it back and expects what was asked for.
    """
    patterns = list(job.get("allow_patterns") or [])
    repo = str(local_repo_path(job["model"]))
    commit = os.path.basename(snapshot_path.rstrip("/"))
    if not hub_cache.is_commit_hash(commit):
        commit = hub_cache.resolve_commit(repo, job.get("revision") or None) or ""
    if not commit:
        return
    _keep_hub_manifest(job, source, repo, commit)
    if not patterns:
        _forget_filter(repo, commit)
        return
    try:
        hub_cache.write_marker(
            repo,
            {
                "model": job.get("model"),
                "revision": commit,
                "bytes": int(job.get("bytes_done") or 0),
                "files": int(job.get("files_total") or 0),
                "evidence": hub_cache.EVIDENCE_DOWNLOAD,
                "allow_patterns": patterns,
                "source": job.get("source") or "",
            },
        )
    except OSError as exc:
        # A marker that could not be written is a verifier that will call this
        # entry partial — worth a line in the log, never worth failing a
        # download that has already landed.
        logger.warning("could not record the download marker for %s: %s", repo, exc)


def _run_download(
    job_id: str,
    source: dict[str, Any],
    plan: list[dict[str, Any]] | None = None,
) -> None:
    job = get_download(job_id)
    if job is None:
        return
    if job_id in _cancelled:
        finished = _set_job(job_id, status="cancelled", finished_at=_now())
        if finished:
            _publish_job(EVENT_CANCELLED, finished)
        return

    started = _set_job(job_id, status="running", started_at=_now())
    if started:
        _publish_job(EVENT_STARTED, started)

    repo_path = local_repo_path(job["model"])
    progress = _PlanProgress(plan) if plan else None
    stop = threading.Event()
    monitor = threading.Thread(
        target=_progress_monitor,
        args=(job_id, repo_path, stop, progress),
        daemon=True,
    )
    monitor.start()

    try:
        if progress is not None:
            path = _download_plan(job_id, job, source, progress)
            done = progress.done
        else:
            from huggingface_hub import snapshot_download

            # No file list from the hub, so no loop to check the cancel flag
            # in: this is one blocking call that always runs to completion.
            # The bytes are on disk regardless of what was asked, so reporting
            # it "cancelled" would call a real, usable download a failure and
            # fail any scheduled deploy waiting on a model that has, in fact,
            # arrived. Only a cancel made *before* the call started (checked
            # above, and on the exception path below) stops anything.
            path = snapshot_download(
                repo_id=job["model"],
                revision=job.get("revision") or None,
                allow_patterns=job.get("allow_patterns") or None,
                cache_dir=str(hub_dir()),
                token=_source_token(source) or None,
                endpoint=source.get("endpoint") or None,
            )
            done, _ = _dir_stats(Path(path))
        stop.set()
        # The marker goes down before the job says ``completed``: whoever
        # waits on that word — a scheduled deploy, presence, replication —
        # reads the snapshot next, and a filtered download read before its
        # filter is recorded is judged against the whole revision (partial).
        latest = get_download(job_id) or job
        _record_download({**latest, "bytes_done": done}, str(path), source)
        finished = _set_job(
            job_id,
            status="completed",
            path=str(path),
            bytes_done=done,
            bytes_total=max(done, job.get("bytes_total") or 0),
            current_file=None,
            cancel_requested=False,
            finished_at=_now(),
        )
        if finished:
            _publish_job(EVENT_COMPLETED, finished)
    except BaseException as exc:  # noqa: BLE001 — surface any failure on the job
        stop.set()
        if job_id in _cancelled:
            finished = _set_job(
                job_id,
                status="cancelled",
                current_file=None,
                cancel_requested=False,
                finished_at=_now(),
            )
            if finished:
                _publish_job(EVENT_CANCELLED, finished)
            return
        finished = _set_job(
            job_id,
            status="failed",
            error=_download_error(exc),
            finished_at=_now(),
        )
        if finished:
            _publish_job(EVENT_FAILED, finished)
    finally:
        stop.set()
        _cancelled.discard(job_id)


#: Files a node fetches at once. The Hub's per-file GETs are independent and a
#: GB10's link is wider than one stream; more than a few is rate-limit risk.
NODE_PARALLEL_FILES = 2

#: Files a node takes from a peer at once: the agent's own cap. Settled by
#: three landed pulls per cell (#475): 8 beat 4 and 2 in every run; see
#: docs/architecture/model-transfer.md.
PEER_PARALLEL_FILES = 8


def _node_record(node_id: str) -> Any:
    from spark_pulse import tools

    # registry-all: looks up the node a job was already bound to
    records = tools.node_registry.list_nodes()
    for record in records:
        if record.id == node_id:
            return record
    raise ValueError(f"node {node_id!r} is no longer registered")


def _forget_filter(repo: str, commit: str) -> None:
    """Drop the filter an earlier marker recorded for a revision now whole.

    A download of the whole revision has no filter. A marker left by a
    filtered download of it, or by narrowing it to the files a run still
    reads (:func:`narrow_model`), would go on telling the verifier, the nodes'
    presence and replication that a subset is all there is to expect.
    """
    marker = hub_cache.read_marker(repo)
    if hub_cache.marker_patterns(marker, commit) is None:
        return
    try:
        Path(hub_cache.marker_path(repo)).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not clear the download marker for %s: %s", repo, exc)


CONTROL_SCOPE = "control"


def store_repo(model: str, scope: str = "") -> Path:
    """Where the manifest and refs for ``model`` are kept for one copy.

    A copy is one place: the control plane's or one node's, so two nodes
    holding different revisions or different filters never share a file.
    """
    return Path(
        hub_cache.entry_dir(str(manifest_store() / (scope or CONTROL_SCOPE)), model)
    )


def store_marker_repo(model: str, scope: str, commit: str) -> Path:
    """The directory whose ``.spark-pulse`` marker belongs to (scope, revision)."""
    return store_repo(model, scope) / "revisions" / commit


def _scope_of(node: str) -> str:
    """The store scope for a node named by id or address: its registry id."""
    from spark_pulse import tools

    try:
        # registry-all: looks up a node a copy was already recorded against
        records = tools.node_registry.list_nodes()
        record = next((r for r in records if node in (r.id, r.address)), None)
    except Exception:  # noqa: BLE001 — fall back to what was named
        record = None
    return record.id if record else node


def _store_manifest(
    model: str, commit: str, ref: str, trees: dict[str, Any], scope: str = ""
) -> None:
    """Keep the manifest and ref the verifier will need, here, for one copy.

    The control plane is the verifier and a node holds only bytes, so what a
    control-only plane knows about the model is what it wrote here, keyed by
    the copy (``scope``: a node id, or the control plane) and the revision.
    """
    repo = store_repo(model, scope)
    _write_manifest(repo, commit, trees)
    (repo / "refs").mkdir(parents=True, exist_ok=True)
    if ref:
        (repo / "refs" / ref).parent.mkdir(parents=True, exist_ok=True)
        (repo / "refs" / ref).write_text(commit, encoding="utf-8")


def _write_manifest(repo: Path, commit: str, trees: dict[str, Any]) -> None:
    """Write ``trees/<commit>.json`` under ``repo``, in the hub cache's format."""
    (repo / "trees").mkdir(parents=True, exist_ok=True)
    (repo / "trees" / f"{commit}.json").write_text(
        json.dumps(trees, indent=1), encoding="utf-8"
    )


def _run_node_download(job_id: str, source: dict[str, Any], target: Any) -> None:
    """Download on a node, through its agent: the manifest is the plan.

    The control plane fetches the hub's file list (a failure fails the job with
    that reason), keeps the manifest, and sends the node exactly the files it
    wants with the hash that vouches for each. The Hub token travels in that one
    command to that one node; nothing here logs it and an error that would carry
    it is scrubbed first.
    """
    job = get_download(job_id)
    if job is None:
        return
    if job_id in _cancelled:
        finished = _set_job(job_id, status="cancelled", finished_at=_now())
        if finished:
            _publish_job(EVENT_CANCELLED, finished)
        _cancelled.discard(job_id)
        return
    started = _set_job(job_id, status="running", started_at=_now())
    if started:
        _publish_job(EVENT_STARTED, started)

    model = job["model"]
    patterns = list(job.get("allow_patterns") or [])
    try:
        manifest = _hub_manifest(model, source, job.get("revision"), patterns or None)
        commit = manifest["commit"]
        plan = manifest["plan"]
        revision = job.get("revision") or "main"
        ref = "" if hub_cache.is_commit_hash(str(revision)) else str(revision)
        scope = target.node_id
        _store_manifest(model, commit, ref, manifest["trees"], scope)
        total = _plan_bytes(plan)
        _set_job(
            job_id, bytes_total=total, files_total=len(plan), revision_commit=commit
        )

        marker = ""
        marker_repo = str(store_marker_repo(model, scope, commit))
        if not patterns:
            # A full download has no filter: one an earlier filtered download
            # of this revision on this node recorded would make the verifier
            # expect a subset of what is here.
            Path(hub_cache.marker_path(marker_repo)).unlink(missing_ok=True)
        if patterns:
            payload = hub_cache.marker_payload(
                model,
                commit,
                {
                    "bytes_present": total,
                    "files_present": len(plan),
                    "evidence": hub_cache.EVIDENCE_DOWNLOAD,
                },
                source=str(source.get("name") or ""),
                allow_patterns=patterns,
            )
            marker = json.dumps(payload, sort_keys=True)
            # The control plane's own copy of the filter, so presence judges the
            # node's snapshot against the files that were asked for.
            hub_cache.write_marker(marker_repo, payload)

        from spark_pulse import tools

        record = _node_record(target.node_id)
        from spark_pulse.tools.download_target import node_ref

        service = tools.node_service.NodeServices()(node_ref(record))

        def on_progress(frame: dict[str, Any]) -> None:
            updated = _set_job(
                job_id,
                bytes_done=min(int(frame.get("bytes_done") or 0), total or 1 << 62),
                current_file=frame.get("current_file") or None,
            )
            if updated and updated.get("status") == "running":
                _publish_job(EVENT_PROGRESS, updated)

        done = service.download_snapshot(
            node_repo_dir(model, target.node_id),
            model,
            commit,
            plan,
            ref=ref,
            endpoint=str(source.get("endpoint") or ""),
            token=_source_token(source),
            trees_json=json.dumps(manifest["trees"], indent=1),
            marker_json=marker,
            parallel_files=NODE_PARALLEL_FILES,
            progress=on_progress,
            cancel=lambda: job_id in _cancelled,
        )
        # The agent hashed every file as it landed; the verdict is still the
        # control plane's, from a listing against the manifest it holds.
        verdict = presence(model, [record.address], revision=commit, services=None)[
            "nodes"
        ][0]
        if verdict.get("state") != hub_cache.STATE_VERIFIED:
            raise RuntimeError(
                f"the node reports the download done but it does not verify: "
                f"{verdict.get('reason') or verdict.get('error') or 'unknown'}"
            )
        finished = _set_job(
            job_id,
            status="completed",
            path=str(done.snapshot_path),
            node_repo_path=str(done.repo_path),
            bytes_done=int(done.bytes_done),
            bytes_total=max(int(done.bytes_done), total),
            current_file=None,
            cancel_requested=False,
            finished_at=_now(),
        )
        if finished:
            _publish_job(EVENT_COMPLETED, finished)
    except BaseException as exc:  # noqa: BLE001 — surface any failure on the job
        kind = getattr(exc, "error_type", "")
        if job_id in _cancelled or kind == "DownloadCancelled":
            finished = _set_job(
                job_id,
                status="cancelled",
                current_file=None,
                cancel_requested=False,
                finished_at=_now(),
            )
            if finished:
                _publish_job(EVENT_CANCELLED, finished)
            return
        message = _scrub(str(exc) or type(exc).__name__, source)
        finished = _set_job(
            job_id,
            status="failed",
            error=message,
            current_file=None,
            finished_at=_now(),
        )
        if finished:
            _publish_job(EVENT_FAILED, finished)
    finally:
        _cancelled.discard(job_id)


def cancel_download(job_id: str) -> dict[str, Any] | None:
    """Request cancellation of a queued or running download job."""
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
    updated = _set_job(job_id, cancel_requested=True)
    return updated


def clear_finished_downloads() -> int:
    """Drop every terminal job now, whatever its age. Returns how many went."""
    with _jobs_lock:
        stale = [k for k, v in _jobs.items() if v.get("status") in TERMINAL_STATES]
        for k in stale:
            _jobs.pop(k, None)
            _notified.discard(k)
    return len(stale)


# ── Distribution ─────────────────────────────────────────────────────────────
#
# Replication copies a *cache entry*, not a snapshot.  ``blobs`` holds the
# bytes, ``snapshots/<commit>`` holds relative symlinks into them, ``refs``
# names the commit and ``trees/<commit>.json`` is the manifest that makes the
# result checkable.  All four go together, in one rsync run, because every
# subset is broken: snapshots without blobs dangles, blobs without snapshots is
# unusable, and a copy made by a tool that does not preserve symlinks arrives
# as an empty snapshot that HuggingFace then silently re-downloads in full.
#
# Nothing is published until it has been verified *on the node*, and nothing
# treats a path existing as proof that it is ready.


def _control_plane_identity() -> str | None:
    """Path to the control-plane key every enrolled node already trusts.

    Each install leaves this key's public half in the node's
    ``authorized_keys`` (``agent.onboarding``), so replication authenticates
    with the one identity the cluster is built around rather than whatever
    personal SSH key the control-plane user happens to have — on a fresh box it
    has none, and rsync would fail for the want of it. Returns ``None`` when the
    agent runtime is not up (tests, an import-time call), and ssh then falls
    back to its default identity as before.
    """
    try:
        from spark_pulse.agent import runtime as agent_runtime
        from spark_pulse.agent.bootstrap import control_plane_keypair
    except Exception:  # pragma: no cover — the agent stack is always importable
        return None
    current = agent_runtime.current()
    if current is None:
        return None
    # Ensures the key exists on disk (idempotent) and returns the keypair; we
    # want its file path to hand ssh with -i.
    control_plane_keypair(current.server)
    return str(current.server.directory / "bootstrap" / "id_ed25519")


def _make_ssh_client(ssh_user: str | None) -> SSHClient:
    """Build the SSH client used for distribution (overridable in tests).

    Strict host-key checking, verified against the control plane's own
    known_hosts — the keys an operator confirmed during bootstrap, written
    there by ``agent.bootstrap.install_agent``. Before that file existed this
    client had never heard of any node and every rsync failed on
    ``No ED25519 host key is known``, which is what made ``ssh-keyscan`` the
    workaround on a real cluster; trusting whatever answers is the opposite of
    what the fingerprint confirmation is for.
    """
    return OpenSSHClient(
        user=ssh_user or None,
        host_key_policy="strict",
        identity_file=_control_plane_identity(),
        known_hosts_file=str(known_hosts_path()),
    )


#: Where a transfer lands before it has earned the right to be the real thing.
#: Under the hub directory so it shares the hub's filesystem, which is what
#: makes the publishing rename atomic rather than a copy.
STAGING_DIRNAME = ".spark-pulse-staging"

#: The verifier is copied to the node and run there by the node's own python.
#: Verifying on the control node would only prove that the control node's copy
#: is fine, which was never in doubt.
REMOTE_HELPER_NAME = "hub_cache.py"
REMOTE_PYTHON = "python3"

#: How often the progress poll asks a node how many bytes have landed.
REPLICATION_POLL_INTERVAL = 5.0

#: Seconds allowed for the small remote commands (mkdir, verify, rename), as
#: opposed to the transfer itself.
CONTROL_COMMAND_TIMEOUT = 300


def _helper_source() -> Path:
    """The local path of the standalone verifier that gets shipped to nodes."""
    return Path(hub_cache.__file__)


def _staging_root(hub: str | None = None) -> str:
    return f"{hub or hub_dir()}/{STAGING_DIRNAME}"


def _remote_helper_path(hub: str | None = None) -> str:
    return f"{_staging_root(hub)}/{REMOTE_HELPER_NAME}"


class _NodeHomeUnknown(RuntimeError):
    """The node's agent does not report its home, so its hub cannot be placed."""


#: Nodes already named once as needing an agent update, so a replication loop
#: says it once per node and not on every call.
_HOME_REFUSAL_LOGGED: set[str] = set()


def _node_hub(node: str) -> str:
    """The hub directory under *the node's own* home, for replication.

    Replication used to write to the control plane's absolute hub path on the
    node, the wrong place on a node whose home differs. The same ``~``-relative
    form the agent ops use is applied here, resolved against the home the
    node's agent reports in its facts (``NodeFacts.home``). An agent without
    ``tilde_paths``, a hub that is not under this machine's home and a node
    nothing is known about keep the absolute path. An agent that reports facts
    but no home is too old for this and is refused, naming the node (logged
    once per node): the agent is updated, never asked over a shell.
    """
    hub = hub_dir()
    if _agent_lacks_tilde(node):
        return str(hub)
    try:
        relative = hub.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(hub)
    facts = _facts_of(node)
    if facts is None:
        return str(hub)
    home = str(getattr(facts, "home", "") or "").strip()
    if not home.startswith("/"):
        message = f"update the agent on {node}: it does not report its home directory"
        if node not in _HOME_REFUSAL_LOGGED:
            _HOME_REFUSAL_LOGGED.add(node)
            logger.warning(message)
        raise _NodeHomeUnknown(message)
    return f"{home.rstrip('/')}/{relative}"


def _q(value: str) -> str:
    return shlex.quote(str(value))


def local_repo_path(model_id: str) -> Path:
    """The local cache entry for ``model_id``.

    The one place a model id becomes a path: its form is checked and the path
    must be directly inside the hub (``hub_cache.entry_dir``).
    """
    return Path(hub_cache.entry_dir(str(hub_dir()), model_id))


#: ``hf cache verify`` asks the hub for the revision's file list and compares
#: the local files against the hashes the hub publishes — SHA-256 for LFS/Xet
#: files, git SHA-1 for the rest. It is the most authoritative check available,
#: and it is only available *here*: it needs the network and, for a gated repo,
#: the token. Both are things a worker node deliberately does not have, which
#: is why the node-side check reads ``trees/<commit>.json`` — the same hashes,
#: cached locally by the download that fetched them.
HF_CLI = "hf"
HF_CLI_TIMEOUT = 900


def verify_local(
    model_id: str,
    revision: str | None = None,
    deep: bool = False,
    use_cli: bool = False,
) -> dict[str, Any]:
    """Verify the control node's own copy of a model.

    Args:
        model_id: The cached model to check.
        revision: Commit or ref; ``None`` resolves ``refs/main``.
        deep: Hash every file, not only compare sizes.
        use_cli: Additionally cross-check against the hub with
            ``hf cache verify``. Requires the network and the token, so it is
            off by default and never runs on a node.
    """
    report = hub_cache.verify_snapshot(
        str(local_repo_path(model_id)), revision, deep=deep
    )
    if use_cli:
        report["hub_cli"] = _hf_cache_verify(model_id, report.get("revision"))
        if report["hub_cli"].get("state") == hub_cache.STATE_PARTIAL:
            report["state"] = hub_cache.STATE_PARTIAL
            report["reason"] = report["hub_cli"].get("reason") or report["reason"]
    return report


def _hf_cache_verify(model_id: str, revision: str | None) -> dict[str, Any]:
    """Cross-check a local entry against the hub with its own CLI.

    Returns a small verdict dict. ``unavailable`` is not a failure: the CLI is
    an optional extra check, and the manifest walk stands on its own.
    """
    if shutil.which(HF_CLI) is None:
        return {"state": "unavailable", "reason": f"{HF_CLI} is not on PATH"}
    # Both go to the command line: neither may read as an option or leave the
    # form of a repository id and a revision.
    if not hub_cache.is_model_id(model_id) or (
        revision and not hub_cache.is_ref_name(revision)
    ):
        return {"state": "unavailable", "reason": "not a model id or revision"}
    argv = [
        HF_CLI,
        "cache",
        "verify",
        model_id,
        "--cache-dir",
        str(hub_dir()),
        "--json",
    ]
    if revision:
        argv += ["--revision", revision]
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=HF_CLI_TIMEOUT
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "unavailable", "reason": str(exc)[:500]}
    if result.returncode != 0:
        return {
            "state": hub_cache.STATE_PARTIAL,
            "reason": (
                result.stderr or result.stdout or "hf cache verify failed"
            ).strip()[:500],
        }
    return {"state": hub_cache.STATE_VERIFIED, "reason": (result.stdout or "").strip()}


def _remote_verify_command(
    repo: str,
    commit: str,
    *,
    require_manifest: bool,
    deep: bool,
    marker: dict[str, Any] | None = None,
    helper: str | None = None,
) -> str:
    """The verifier invocation to run on a node."""
    args = [
        REMOTE_PYTHON,
        helper or _remote_helper_path(),
        "verify",
        "--repo",
        repo,
        "--revision",
        commit,
    ]
    if require_manifest:
        args.append("--require-manifest")
    if deep:
        args.append("--deep")
    if marker is not None:
        args.extend(["--write-marker", json.dumps(marker, sort_keys=True)])
    return " ".join(_q(a) for a in args)


def _publish_command(staging: str, final: str) -> str:
    """Swap a verified staging directory into place with one rename.

    The old entry is moved aside first and deleted afterwards, so at no moment
    is there a half-written entry at the published path: a reader sees either
    the previous copy or the new one.
    """
    replaced = f"{final}.sp-replaced"
    return (
        f"set -e; rm -rf {_q(replaced)}; "
        f"if [ -e {_q(final)} ]; then mv {_q(final)} {_q(replaced)}; fi; "
        f"mv {_q(staging)} {_q(final)}; rm -rf {_q(replaced)}"
    )


def _parse_report(stdout: str) -> dict[str, Any] | None:
    """Read the verifier's JSON report out of a remote command's stdout."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "state" in parsed:
            return parsed
    return None


def _remote_bytes(ssh: SSHClient, node: str, path: str) -> int:
    """Apparent bytes currently under ``path`` on ``node``. 0 when unknown.

    Asked of the shipped verifier rather than of ``du``, whose ``-b`` is
    GNU-only and whose default answer is block usage rather than the byte count
    a progress bar has to compare against the manifest.
    """
    # The verifier sits beside the staging directories it measures, wherever
    # that is on this node.
    helper = _remote_helper_path()
    parent = posixpath.dirname(path.rstrip("/"))
    if posixpath.basename(parent) == STAGING_DIRNAME:
        helper = f"{parent}/{REMOTE_HELPER_NAME}"
    command = " ".join(
        _q(part) for part in (REMOTE_PYTHON, helper, "du", "--path", path)
    )
    try:
        result = ssh.exec(node, command, timeout=60)
    except (SSHError, OSError):
        return 0
    for line in reversed((result.stdout or "").strip().splitlines()):
        try:
            parsed = json.loads(line.strip())
        except ValueError:
            continue
        if isinstance(parsed, dict) and "bytes" in parsed:
            return int(parsed["bytes"])
    return 0


class _ProgressPoller:
    """Reports real bytes on the node against the bytes the manifest expects.

    A hundred-gigabyte transfer takes hours, and an operator watching it needs
    to know it is moving and roughly when it ends — which a spinner cannot say.
    The poll is a ``du`` over the multiplexed connection the transfer is
    already using, so it costs nothing beside the transfer itself.
    """

    def __init__(
        self,
        ssh: SSHClient,
        node: str,
        path: str,
        model_id: str,
        bytes_total: int,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        interval: float | None = None,
        host: str = "",
    ):
        self._ssh = ssh
        self._node = node
        # Which node this is about, and which address to ask, are two things:
        # the poll goes over the transfer's own connection (the fabric, when
        # there is one) while every event still names the node the operator
        # registered.
        self._host = host or node
        self._path = path
        self._model = model_id
        self._total = bytes_total
        self._on_progress = on_progress
        # Read at construction, not at import, so a test can shorten it.
        self._interval = (
            REPLICATION_POLL_INTERVAL if interval is None else max(0.01, interval)
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.bytes_done = 0

    def __enter__(self) -> _ProgressPoller:
        self._thread = threading.Thread(
            target=self._run, name=f"model-repl-{self._node}", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            done = _remote_bytes(self._ssh, self._host, self._path)
            if done <= 0:
                continue
            self.bytes_done = done
            update = {
                "model": self._model,
                "node": self._node,
                "bytes_done": done,
                "bytes_total": self._total,
            }
            if self._on_progress is not None:
                self._on_progress(dict(update))
            publish_event(EVENT_REPLICATION_PROGRESS, self._model, update)


def replicate_to_nodes(
    model_id: str,
    nodes: list[str],
    ssh_user: str | None = None,
    timeout: int = 3600,
    client: SSHClient | None = None,
    revision: str | None = None,
    deep: bool = False,
    force: bool = False,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    via: str | None = None,
    services: Any | None = None,
    lock_held: bool = False,
) -> dict[str, Any]:
    """Replicate a model's cache entry to each node, verified before publish.

    How the bytes travel is ``models.replicate_via`` (``via`` overrides it).
    ``auto`` has the destination's agent *pull* the snapshot from this machine's
    agent (:func:`_replicate_pull`: mTLS, a ticket, hashes checked as it lands)
    when both agents have the ``peer_pull`` capability, and uses rsync over SSH,
    with a warning on the result, for an agent that lacks it. ``rsync`` is
    always SSH; ``pull`` is always the agents and reports its failure rather
    than falling back. Verification and the completion marker mean the same in
    both: the node's own listing is judged here against the manifest, and a
    filtered download's subset travels with its filter.

    Per node: stage, transfer, verify on the node, then one rename to publish.
    A node that already holds a verified copy of the same commit is skipped, so
    calling this twice costs one SSH round trip rather than a re-transfer, and
    a run interrupted halfway resumes from the staging directory it left.

    The HuggingFace token never leaves the control node.  The control node
    downloads with it once; nodes receive files and are handed no credential at
    all, which is what lets a gated model resolve on a worker — the hub cache
    is consulted before the network, and :func:`worker_env` then closes the
    network off entirely.

    Args:
        model_id: Model whose cache entry is replicated.
        nodes: Node addresses to replicate to.
        ssh_user: SSH login, when the default is not right.
        timeout: Seconds allowed for one node's transfer.
        client: SSH transport (tests inject a double).
        revision: Commit or ref; ``None`` resolves ``refs/main``.
        deep: Hash every file on the node as well as checking sizes.
        force: Re-transfer even to a node that already verifies.
        on_progress: Called with a progress dict as bytes land on each node.
        via: ``auto``, ``rsync`` or ``pull``; ``None`` reads the setting.
        services: Node-service resolver for the agent path (tests inject one).
        lock_held: The caller already holds the repository's lock
            (:mod:`repo_locks`), as a deploy's copy step does.

    Returns:
        A result dict with one entry per node carrying its state, byte counts
        and, when it did not succeed, what is missing.

    Raises:
        ValueError: The model is not cached locally, no nodes were given, or
            the local copy does not itself verify — replicating a broken source
            only spreads it — or another copy, narrowing or deletion of it is
            running: two of them at once publish over each other and lose it.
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
    repo_path = local_repo_path(model_id)
    if not repo_path.is_dir():
        raise ValueError(f"Model not in local cache: {model_id}")
    if not nodes:
        raise ValueError("No nodes specified")

    source = hub_cache.verify_snapshot(str(repo_path), revision, deep=deep)
    if source["state"] != hub_cache.STATE_VERIFIED:
        raise ValueError(
            f"Local copy of {model_id} is {source['state']}: {source['reason']}"
        )
    commit = str(source["revision"])
    # Demand of the replica exactly the proof we hold of the source: when the
    # local entry carries a manifest the replica must match it, and when it
    # does not, no copy of it could ever produce one.
    require_manifest = source["evidence"] in (
        hub_cache.EVIDENCE_MANIFEST,
        hub_cache.EVIDENCE_HASHES,
    )
    # Two different numbers, and conflating them is how a progress bar ends up
    # stuck at 103%. ``bytes_total`` is what will land on the node — the whole
    # entry, manifest and refs included — and is the denominator progress is
    # measured against. ``manifest_bytes`` is what the revision's files weigh,
    # and is what verification counts.
    bytes_total = int(hub_cache.tree_bytes(str(repo_path))["bytes"])
    manifest_bytes = int(source["bytes_expected"])

    via = (via or config.models_replicate_via).strip().lower()
    if via not in REPLICATE_VIA:
        raise ValueError(f"replicate via must be one of {', '.join(REPLICATE_VIA)}")
    ssh_holder: list[SSHClient] = []
    ssh_lock = threading.Lock()

    def _ssh() -> SSHClient:
        # Only a node that is copied to over SSH needs a client at all, and
        # the nodes are copied to in parallel: one client, built once.
        with ssh_lock:
            if not ssh_holder:
                ssh_holder.append(client or _make_ssh_client(ssh_user))
            return ssh_holder[0]

    final_dir = f"{hub_dir()}/{repo_dir_name(model_id)}"
    staging_dir = f"{_staging_root()}/{repo_dir_name(model_id)}"
    # The node is shipped exactly what is here, which for a filtered download
    # is the subset that was asked for — so the marker it verifies against has
    # to name the same filter, or the node counts files nobody fetched.
    marker = hub_cache.marker_payload(
        model_id,
        commit,
        source,
        source=_control_hostname(),
        allow_patterns=source.get("allow_patterns"),
    )

    def _one(node: str) -> dict[str, Any]:
        started = time.monotonic()
        warnings: list[str] = []
        fell_back = False
        mode, why = _choose_transport(model_id, node, via)
        if mode == "pull":
            publish_event(
                EVENT_REPLICATION_STARTED,
                model_id,
                {
                    "model": model_id,
                    "node": node,
                    "bytes_total": bytes_total,
                    "transfer_via": "pull",
                },
            )
            try:
                entry = _replicate_pull(
                    model_id=model_id,
                    node=node,
                    local_repo=repo_path,
                    commit=commit,
                    patterns=source.get("allow_patterns"),
                    marker=marker,
                    bytes_total=bytes_total,
                    deep=deep,
                    force=force,
                    on_progress=on_progress,
                    services=services,
                )
            except (_PullTransferError, _PullUnavailable) as exc:
                # Only a failure to serve or to transfer is the agents' route
                # being unavailable; what is wrong with the node afterwards
                # (a verdict that could not be had) is not cured by copying again.
                reason = _scrub_error(exc)
                if via == "pull":
                    entry = _node_result(
                        node,
                        revision=commit,
                        bytes_total=bytes_total,
                        transfer_via="pull",
                        error=reason,
                        reason="could not pull from the source node",
                    )
                else:
                    logger.warning("pull to %s failed, using SSH: %s", node, reason)
                    warnings.append(
                        f"the agents could not copy {model_id} to {node} ({reason}); "
                        "SSH was used instead"
                    )
                    publish_event(
                        EVENT_REPLICATION_PULL_FAILED,
                        model_id,
                        {"model": model_id, "node": node, "error": reason},
                    )
                    mode = "rsync"
                    fell_back = True
            except (
                Exception
            ) as exc:  # noqa: BLE001 — the copy may have landed; say what failed
                entry = _node_result(
                    node,
                    revision=commit,
                    bytes_total=bytes_total,
                    transfer_via="pull",
                    error=_scrub_error(exc),
                    reason="the copy could not be checked",
                )
        elif mode == "refused":
            entry = _node_result(
                node,
                revision=commit,
                bytes_total=bytes_total,
                transfer_via="pull",
                error=why,
                reason="the agents cannot copy this model",
            )
        else:
            if why:
                warnings.append(why)
        if mode == "rsync":
            # After a pull that fell back, the pull's started event stands: one
            # per node, not one per route tried.
            entry = _rsync_one(node, announce=not fell_back)
        entry["warnings"] = warnings
        entry["duration_s"] = round(time.monotonic() - started, 2)
        publish_event(
            EVENT_REPLICATION_VERIFIED if entry["ok"] else EVENT_REPLICATION_FAILED,
            model_id,
            dict(entry),
        )
        return entry

    def _rsync_one(node: str, announce: bool = True) -> dict[str, Any]:
        ssh = _ssh()
        # Which address the bytes travel over is decided here, once per node,
        # and reported: a 22 GB model over a Wi-Fi management NIC is fifteen
        # minutes and over the ConnectX fabric it is under one, and an
        # operator watching the slow one deserves to be told which they got.
        route = _transfer_route(node)
        if not announce:
            # The pull's started event stands; say which wire the copy is on.
            publish_event(
                EVENT_REPLICATION_PROGRESS,
                model_id,
                {
                    "model": model_id,
                    "node": node,
                    "bytes_done": 0,
                    "bytes_total": bytes_total,
                    "transfer_address": route.address,
                    "transfer_via_fabric": route.via_fabric,
                },
            )
        if announce:
            publish_event(
                EVENT_REPLICATION_STARTED,
                model_id,
                {
                    "model": model_id,
                    "node": node,
                    "bytes_total": bytes_total,
                    "transfer_address": route.address,
                },
            )
        entry = _replicate_one(
            ssh=ssh,
            node=node,
            route=route,
            model_id=model_id,
            local_repo=repo_path,
            final_dir=final_dir,
            staging_dir=staging_dir,
            commit=commit,
            marker=marker,
            bytes_total=bytes_total,
            require_manifest=require_manifest,
            deep=deep,
            force=force,
            timeout=timeout,
            on_progress=on_progress,
        )
        return entry

    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
        results = list(pool.map(_one, nodes))

    return {
        "model": model_id,
        "path": str(repo_path),
        "revision": commit,
        "bytes_total": bytes_total,
        "manifest_bytes": manifest_bytes,
        "local": source,
        "results": results,
        "ok": all(r["ok"] for r in results),
        "warnings": [w for r in results for w in r.get("warnings", [])],
    }


def _transfer_route(node: str) -> Any:
    """Where this node's bytes should go, through the switch.

    A thin wrapper so the decision is one name in this module and a test can
    replace it without reaching into the node-service package.
    """
    from spark_pulse import tools

    return tools.node_service.transfer_route(node)


# ── Copying between nodes through the agents (#313) ─────────────────────────

#: ``models.replicate_via``.
REPLICATE_VIA = ("auto", "rsync", "pull")

#: The agent capability that says it answers ``DownloadSnapshot.peer``.
CAP_PEER_PULL = "peer_pull"

#: A serve lives at most this long (the agent refuses more), so a transfer
#: slower than that is carried over several serves, each resuming the last.
PULL_TTL_SECONDS = 900

#: Serves one pull may use before it gives up.
MAX_PULL_ATTEMPTS = 12

#: Failures a second serve cannot cure: bad bytes, a refusal, and the node's own
#: disk (full, not writable, read-only, a staged copy that did not check out).
#: A transient I/O error (``OSError``) and a failed swap (``SwapFailed``) are not
#: here: the agent keeps the staging for them, but nothing re-serves for them.
_FINAL_PULL_ERRORS = frozenset(
    {
        "HashMismatch",
        "ValueError",
        "DownloadCancelled",
        "DiskFull",
        "PermissionError",
        "ReadOnlyFilesystem",
        "StagedCheckFailed",
    }
)

#: What the agent says when the source listener's time ran out: the listener's
#: own refusal (``TicketExpired``), or a stream it cut at its deadline
#: (``TransferInterrupted``: a short read, a refused or reset connection; it
#: only counts after a serve's whole lifetime).
_PULL_TTL_REFUSAL = "TicketExpired"
_PULL_STREAM_CUT = "TransferInterrupted"

#: How many cuts of a stream *before* the serve's lifetime are carried on by a
#: new serve (#405). The destination resumes from what it staged, so a network
#: blip costs a reconnect; a link that keeps cutting is still a failure, and
#: falls back to rsync, after this many.
MAX_EARLY_CUT_RETRIES = MAX_PULL_ATTEMPTS // 4
assert MAX_EARLY_CUT_RETRIES < MAX_PULL_ATTEMPTS


class _PullUnavailable(Exception):
    """The agents cannot copy this snapshot (before a byte was asked for)."""


class _PullTransferError(Exception):
    """Serving or transferring through the agents failed."""


_SECRET_SHAPES = re.compile(
    r"v1\.[A-Za-z0-9_\-=]+\.[A-Za-z0-9_\-=]*|[Bb]earer\s+\S+", re.ASCII
)


_HUB_REFUSAL = "must sit directly inside a hub directory"


def _repo_refusal(text: str) -> str:
    """Put the agent's refusal of a repository path in the operator's terms.

    The agent holds every repository path it writes, serves or removes to a
    ``models--*`` entry directly inside a ``hub`` directory; the control plane
    only ever builds such a path, so seeing this means a cache layout it does
    not know (a ``HF_HOME`` whose hub is not named ``hub`` on that node).
    """
    if _HUB_REFUSAL in text or "must name a models--* directory" in text:
        return (
            "the node refused the model's location: models are kept in a "
            "`models--*` folder directly inside a `hub` folder of the Hugging Face "
            f"cache ({text})"
        )
    return text


def _scrub_error(exc: BaseException) -> str:
    """An error's text without a ticket or a bearer credential, then truncated.

    Redaction comes first: truncating a long ticket would leave a prefix of it
    that no pattern recognises.
    """
    text = _SECRET_SHAPES.sub("[REDACTED]", str(exc) or type(exc).__name__)
    return _repo_refusal(text)[:500]


def _record_for(node: str) -> Any | None:
    """The registry record a node named by id or address is."""
    from spark_pulse import tools

    try:
        # registry-all: looks up a node a copy was already addressed to
        records = tools.node_registry.list_nodes()
    except Exception:  # noqa: BLE001 — no registry: nothing is known
        return None
    return next((r for r in records if node in (r.id, r.address)), None)


def _control_record() -> Any | None:
    from spark_pulse import tools

    try:
        # registry-all: the control node is the source whatever its admission state
        records = tools.node_registry.list_nodes()
    except Exception:  # noqa: BLE001
        return None
    return next((r for r in records if r.is_control_plane), None)


def _can_pull(record: Any) -> bool | None:
    """Whether a node's agent has ``peer_pull``: ``None`` when it never said."""
    from spark_pulse import tools

    try:
        facts = tools.node_facts.facts_for(record.id)
    except Exception:  # noqa: BLE001 — never asked is unknown
        return None
    if facts is None:
        return None
    return CAP_PEER_PULL in list(getattr(facts, "capabilities", None) or [])


def _label_of(record: Any) -> str:
    return str(getattr(record, "name", "") or getattr(record, "id", ""))


def _choose_transport(model_id: str, node: str, via: str) -> tuple[str, str]:
    """``(mode, note)``: ``pull``, ``rsync`` or ``refused``, and why when it matters.

    The agents' route needs both ends to answer ``peer_pull``. An agent that
    *reported* it lacks the capability is the one case that is said aloud
    (``auto`` copies over SSH and warns; ``pull`` is refused); an agent nothing
    is known about (simulation, an SSH-only node) is not judged, and ``auto``
    keeps the SSH route it always had.
    """
    if via == "rsync":
        return "rsync", ""
    source, dest = _control_record(), _record_for(node)
    if source is None or dest is None or getattr(dest, "is_control_plane", False):
        if via == "pull":
            return "refused", f"{node} is not a node this control plane can pull to"
        return "rsync", ""
    verdicts = [(source, _can_pull(source)), (dest, _can_pull(dest))]
    old = [r for r, can in verdicts if can is False]
    if old:
        names = ", ".join(_label_of(r) for r in old)
        if via == "pull":
            return "refused", (
                f"the agent on {names} predates node-to-node copies "
                f"(no {CAP_PEER_PULL} capability); update it, or set "
                "models.replicate_via to auto or rsync"
            )
        return "rsync", (
            f"the agent on {names} predates node-to-node copies "
            f"(no {CAP_PEER_PULL} capability), so {model_id} was copied over SSH; "
            "update the agent to use the agents' own route"
        )
    if via == "auto" and any(can is None for _r, can in verdicts):
        return "rsync", ""
    return "pull", ""


def _pull_plan(
    local_repo: Path, commit: str, patterns: list[str] | None
) -> tuple[list[dict[str, Any]], str, str]:
    """``(files, trees_json, ref)`` for the copy of ``commit`` held at ``local_repo``.

    The files are the manifest narrowed by the marker's filter, each with the
    hash the destination will hold the bytes to. A manifest that is missing, or
    a file in it with no hash, is a snapshot nothing could vouch for in flight.
    """
    repo = str(local_repo)
    manifest = hub_cache.read_manifest(repo, commit)
    if manifest is None:
        raise _PullUnavailable(
            "the copy here carries no readable manifest, so nothing could "
            "check the bytes as they land"
        )
    files: list[dict[str, Any]] = []
    for path, entry in sorted(hub_cache.filter_manifest(manifest, patterns).items()):
        sha256 = str(entry.get("lfs_sha256") or "").lower()
        git_sha1 = "" if sha256 else str(entry.get("blob_id") or "").lower()
        if not (sha256 or git_sha1):
            raise _PullUnavailable(f"{path} has no hash in the manifest")
        files.append(
            {
                "path": path,
                "size": int(entry.get("size") or 0),
                "sha256": sha256,
                "git_sha1": git_sha1,
            }
        )
    if not files:
        raise _PullUnavailable("the manifest lists no file to copy")
    trees = Path(hub_cache.manifest_path(repo, commit)).read_text(encoding="utf-8")
    ref = ""
    refs = local_repo / "refs"
    if (refs / "main").is_file() and (refs / "main").read_text().strip() == commit:
        ref = "main"
    return files, trees, ref


def _replicate_pull(
    *,
    model_id: str,
    node: str,
    local_repo: Path,
    commit: str,
    patterns: list[str] | None,
    marker: dict[str, Any],
    bytes_total: int,
    deep: bool,
    force: bool,
    on_progress: Callable[[dict[str, Any]], None] | None,
    services: Any | None,
) -> dict[str, Any]:
    """Copy one node's replica through the two agents, then judge it here.

    The control plane mints a ticket and has the source agent open a one-peer
    listener (:func:`snapshot_ticket.serve_to_peer`); the destination agent
    dials it, reads exactly the manifest's files, hashes them as they land and
    writes the layout and the completion marker (the marker carries a filtered
    copy's filter, as the rsync path's does). Then the node's own listing goes
    through :func:`hub_cache.verify_listing`: only that makes the model present.
    """
    from spark_pulse.agent.errors import NodeOperationError
    from spark_pulse.tools import snapshot_ticket
    from spark_pulse.tools.download_target import node_ref

    source, dest = _control_record(), _record_for(node)
    if source is None or dest is None:
        raise _PullUnavailable("the source or the destination is not registered")
    result = _node_result(
        node, revision=commit, bytes_total=bytes_total, transfer_via="pull"
    )
    if not force:
        row = presence(model_id, [node], revision=commit, deep=deep, services=services)[
            "nodes"
        ][0]
        if row["state"] == hub_cache.STATE_VERIFIED:
            return _node_result(
                node,
                ok=True,
                skipped=True,
                published=True,
                state=row["state"],
                reason="node already holds a verified copy of this revision",
                revision=commit,
                bytes_done=bytes_total,
                bytes_total=bytes_total,
                bytes_verified=int(row.get("bytes_present") or 0),
                verified_at=row.get("verified_at"),
                transfer_via="pull",
            )

    files, trees_json, ref = _pull_plan(local_repo, commit, patterns)
    paths = [f["path"] for f in files]
    resolve = _node_services(services)
    dest_service = resolve(node_ref(dest))
    source_repo = node_repo_dir(model_id, source.address)
    dest_repo = node_repo_dir(model_id, node)
    plan_bytes = sum(int(f["size"]) for f in files)

    def _progress(frame: dict[str, Any]) -> None:
        update = {
            "model": model_id,
            "node": node,
            "bytes_done": int(frame.get("bytes_done") or 0),
            "bytes_total": bytes_total or plan_bytes,
        }
        if on_progress is not None:
            on_progress(dict(update))
        publish_event(EVENT_REPLICATION_PROGRESS, model_id, update)

    done: Any = None
    served: dict[str, Any] = {}
    early_cuts = 0
    try:
        for attempt in range(1, MAX_PULL_ATTEMPTS + 1):
            served = snapshot_ticket.serve_to_peer(
                source=source,
                dest=dest,
                repo_path=source_repo,
                revision=commit,
                files=paths,
                ttl_seconds=PULL_TTL_SECONDS,
                services=resolve,
            )
            began = time.monotonic()
            try:
                done = dest_service.download_snapshot(
                    dest_repo,
                    model_id,
                    commit,
                    files,
                    ref=ref,
                    trees_json=trees_json,
                    marker_json=json.dumps(marker, sort_keys=True),
                    parallel_files=PEER_PARALLEL_FILES,
                    progress=_progress,
                    force=force or deep,
                    peer={
                        "source_node_id": snapshot_ticket.agent_id_of(source),
                        "addresses": served["addresses"],
                        "port": served["port"],
                        "ticket": served["ticket"],
                    },
                )
                break
            except NodeOperationError as exc:
                # A serve that ran out its time mid-transfer is carried on by the
                # next one: the destination resumes from what it already holds.
                outlived = time.monotonic() - began >= PULL_TTL_SECONDS - 60
                cut = exc.error_type == _PULL_STREAM_CUT
                # A cut before the serve ran out (a network blip) is carried
                # on too, a bounded number of times: the staged bytes resume.
                if cut and not outlived:
                    early_cuts += 1
                resumable = exc.error_type == _PULL_TTL_REFUSAL or (
                    cut and (outlived or early_cuts <= MAX_EARLY_CUT_RETRIES)
                )
                if exc.error_type in _FINAL_PULL_ERRORS or not resumable:
                    raise
                if attempt == MAX_PULL_ATTEMPTS:
                    raise
            finally:
                try:
                    snapshot_ticket.stop_serve(
                        source, served["serve_id"], services=resolve
                    )
                except Exception as exc:  # noqa: BLE001 — closing is best effort
                    logger.debug(
                        "could not stop serve %s: %s", served.get("serve_id"), exc
                    )
    except Exception as exc:  # noqa: BLE001 — serving or transferring failed
        # Only this part is "the agents could not copy it": what happens
        # after (the verdict) is judged on its own and never re-copies.
        raise _PullTransferError(_scrub_error(exc)) from exc

    address = str(getattr(done, "address_used", "") or "")
    result.update(
        {
            "bytes_done": int(getattr(done, "bytes_done", 0) or 0),
            "transfer_address": address or (served.get("addresses") or [""])[0],
            "transfer_via_fabric": bool(served.get("via_fabric")),
            "transfer_reason": str(served.get("address_reason") or ""),
        }
    )
    row = presence(model_id, [node], revision=commit, deep=deep, services=services)[
        "nodes"
    ][0]
    result.update(
        {
            "state": row["state"],
            "reason": row.get("reason", ""),
            "missing": row.get("missing") or [],
            "missing_count": int(row.get("missing_count") or 0),
            "bytes_verified": int(row.get("bytes_present") or 0),
        }
    )
    if row["state"] != hub_cache.STATE_VERIFIED:
        result["error"] = (
            f"verification failed on {node}: "
            f"{row.get('reason') or row.get('error') or 'unknown'}"
        )
        return result
    result.update(
        {"ok": True, "published": True, "verified_at": row.get("verified_at")}
    )
    return result


def _control_hostname() -> str:
    """Best-effort name of this control node, recorded in the marker."""
    try:
        return socket.gethostname()
    except OSError:  # pragma: no cover — defensive
        return ""


def _node_result(node: str, **fields: Any) -> dict[str, Any]:
    """A per-node result with every key present, whatever happened."""
    base: dict[str, Any] = {
        "node": node,
        "ok": False,
        "state": hub_cache.STATE_ABSENT,
        "error": None,
        "reason": "",
        "revision": None,
        # Bytes on the node's disk, against the bytes the whole entry weighs.
        "bytes_done": 0,
        "bytes_total": 0,
        # Bytes the verification actually accounted for against the manifest.
        "bytes_verified": 0,
        "missing": [],
        "missing_count": 0,
        "verified_at": None,
        "published": False,
        "skipped": False,
        # Stated rather than implied: a node is never handed a hub credential.
        "token_sent": False,
        # Which address the bytes actually travelled over, and why that one.
        # Empty until a route has been chosen.
        "transfer_address": "",
        "transfer_via_fabric": False,
        "transfer_reason": "",
        # How: ``rsync`` over SSH, or ``pull`` through the two agents (#313).
        "transfer_via": "rsync",
        "warnings": [],
    }
    base.update(fields)
    return base


def _replicate_one(
    *,
    ssh: SSHClient,
    node: str,
    route: Any = None,
    model_id: str,
    local_repo: Path,
    final_dir: str,
    staging_dir: str,
    commit: str,
    marker: dict[str, Any],
    bytes_total: int,
    require_manifest: bool,
    deep: bool,
    force: bool,
    timeout: int,
    on_progress: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    """Stage, transfer, verify and publish one node's replica.

    ``node`` is the address the node is registered at — what every event and
    every result is keyed on. ``route`` says which address the bytes go over,
    which is the fabric's when there is one. They are the same machine and two
    different links.
    """
    route = route if route is not None else _transfer_route(node)
    host = route.address
    # The node's own hub: the same ``~``-relative place the agent ops use,
    # resolved against its home (absolute for an agent without ``tilde_paths``).
    result = _node_result(
        node,
        revision=commit,
        bytes_total=bytes_total,
        transfer_address=host,
        transfer_via_fabric=route.via_fabric,
        transfer_reason=route.reason,
    )
    try:
        node_hub = _node_hub(node)
    except _NodeHomeUnknown as exc:
        result["error"] = str(exc)
        result["reason"] = "the node's agent is too old to place the copy"
        return result
    local_hub = str(hub_dir())
    if node_hub != local_hub:
        final_dir = node_hub + final_dir[len(local_hub) :]
        staging_dir = _staging_root(node_hub) + staging_dir[len(_staging_root()) :]
    helper = _remote_helper_path(node_hub)
    try:
        prepared = ssh.exec(
            host,
            f"mkdir -p {_q(_staging_root(node_hub))}",
            timeout=CONTROL_COMMAND_TIMEOUT,
        )
        if not prepared.ok:
            result["error"] = (
                prepared.stderr or prepared.stdout or "mkdir failed"
            ).strip()[:500]
            result["reason"] = "could not create the staging directory"
            return result
        ssh.copy(
            str(_helper_source()),
            host,
            helper,
            timeout=CONTROL_COMMAND_TIMEOUT,
        )

        if not force:
            already = _remote_verify(
                ssh,
                host,
                final_dir,
                commit,
                require_manifest=require_manifest,
                deep=False,
                helper=helper,
            )
            if already is not None and already["state"] == hub_cache.STATE_VERIFIED:
                return _node_result(
                    node,
                    ok=True,
                    skipped=True,
                    published=True,
                    state=already["state"],
                    reason="node already holds a verified copy of this revision",
                    revision=commit,
                    bytes_done=bytes_total,
                    bytes_total=bytes_total,
                    bytes_verified=int(already.get("bytes_present") or 0),
                    verified_at=already.get("verified_at"),
                    transfer_address=host,
                    transfer_via_fabric=route.via_fabric,
                    transfer_reason=route.reason,
                )

        with _ProgressPoller(
            ssh,
            node,
            staging_dir,
            model_id,
            bytes_total,
            on_progress,
            host=host,
        ) as poller:
            # One rsync run for the whole entry — blobs, snapshots, refs and
            # trees — with symlinks intact, resumable and uncompressed. See
            # OpenSSHClient.copy_dir for the flags and why each is there.
            ssh.copy_dir(str(local_repo), host, staging_dir, timeout=timeout)
        result["bytes_done"] = poller.bytes_done or _remote_bytes(
            ssh, host, staging_dir
        )

        report = _remote_verify(
            ssh,
            host,
            staging_dir,
            commit,
            require_manifest=require_manifest,
            deep=deep,
            marker=marker,
            helper=helper,
        )
        if report is None:
            result["error"] = "the node did not return a verification report"
            result["reason"] = "verification could not be run on the node"
            return result
        result.update(
            {
                "state": report["state"],
                "reason": report.get("reason", ""),
                "missing": report.get("missing") or [],
                "missing_count": int(report.get("missing_count") or 0),
                "bytes_verified": int(report.get("bytes_present") or 0),
            }
        )
        if report["state"] != hub_cache.STATE_VERIFIED:
            result["error"] = f"verification failed on {node}: {report.get('reason')}"
            # The staging directory is deliberately left in place: the next run
            # resumes from it instead of starting the transfer over.
            return result

        published = ssh.exec(
            host,
            _publish_command(staging_dir, final_dir),
            timeout=CONTROL_COMMAND_TIMEOUT,
        )
        if not published.ok:
            result["error"] = (
                published.stderr or published.stdout or "publish failed"
            ).strip()[:500]
            result["reason"] = "verified, but the rename into place failed"
            return result
        result.update(
            {
                "ok": True,
                "published": True,
                "verified_at": report.get("verified_at")
                or (report.get("marker") or {}).get("verified_at"),
            }
        )
        return result
    except (SSHError, RuntimeError, OSError) as exc:
        result["error"] = str(exc)[:500]
        result["reason"] = "transport failure"
        return result


def _remote_verify(
    ssh: SSHClient,
    node: str,
    repo: str,
    commit: str,
    *,
    require_manifest: bool,
    deep: bool,
    marker: dict[str, Any] | None = None,
    helper: str | None = None,
) -> dict[str, Any] | None:
    """Run the shipped verifier on a node and return its report."""
    command = _remote_verify_command(
        repo,
        commit,
        require_manifest=require_manifest,
        deep=deep,
        marker=marker,
        helper=helper,
    )
    result = ssh.exec(node, command, timeout=CONTROL_COMMAND_TIMEOUT)
    return _parse_report(result.stdout)


def _node_services(services: Any | None = None) -> Callable[[Any], Any]:
    """The resolver every node — including this one — is reached through."""
    if services is not None:
        return services
    from spark_pulse import tools

    return tools.node_service.NodeServices()


#: The store marker's ``source`` for a manifest presence fetched from the hub
#: for a node whose download this side never saw.
_FETCHED_SOURCE = "presence-fetch"
_manifest_fetches: set[tuple[str, str]] = set()
_manifest_fetches_lock = threading.Lock()


def _stored_copy(
    model: str, scope: str, revision: str | None
) -> tuple[str, dict[str, Any], list[str] | None] | None:
    """``(commit, manifest, patterns)`` kept for one node's copy, or ``None``.

    Read from the store only: a read path never reaches the Hub. With nothing
    stored the copy is unverifiable (see :func:`_fetch_manifest_once`).
    """
    repo = str(store_repo(model, scope))
    commit = hub_cache.resolve_commit(repo, revision)
    manifest = hub_cache.read_manifest(repo, commit) if commit else None
    if commit is None or manifest is None:
        return None
    patterns = hub_cache.marker_patterns(
        hub_cache.read_marker(str(store_marker_repo(model, scope, commit))), commit
    )
    return commit, manifest, patterns


def _stored_manifest_of(model: str, commit: str) -> dict[str, Any] | None:
    """The manifest of ``commit`` from any copy's store, or ``None``.

    A manifest is the revision's file list, the same whichever machine it was
    stored for, so the one kept for another copy proves this one too. The
    filter is not: it stays with the copy it narrowed. This is what is left
    to judge by when the hub no longer has the revision (a repository whose
    history was rewritten answers "revision not found" for it).
    """
    try:
        scopes = sorted(p for p in manifest_store().iterdir() if p.is_dir())
    except OSError:
        return None
    for scope in scopes:
        found = hub_cache.read_manifest(hub_cache.entry_dir(str(scope), model), commit)
        if found is not None:
            return found
    return None


def _fetch_manifest_once(
    model: str, scope: str, revision: str | None
) -> tuple[str, dict[str, Any], list[str] | None] | None:
    """Fetch the hub's manifest for a node's copy and keep it, once.

    Only for a node that reported a non-empty listing and has nothing stored
    (a standby that never ran the download: the store is on the leader's
    disk), and at most once per (repo, revision) for the life of the process,
    so a page that polls presence cannot become a hub client. The filter a
    filtered download used lives with the node's marker, not here, so the
    store marker written beside it says ``presence-fetch`` and presence reads
    the filter off the node's own marker instead (``_filter_unknown``).
    """
    key = (repo_dir_name(model), str(revision or ""))
    with _manifest_fetches_lock:
        if key in _manifest_fetches:
            return _stored_copy(model, scope, revision)
        _manifest_fetches.add(key)
    try:
        fetched = _hub_manifest(model, get_source(None), revision, None)
        ref = (
            ""
            if revision and hub_cache.is_commit_hash(str(revision))
            else str(revision or "main")
        )
        _store_manifest(model, fetched["commit"], ref, fetched["trees"], scope)
    except Exception:  # noqa: BLE001 — the hub cannot be asked: unverifiable
        return None
    _mark_filter_unknown(model, scope, fetched["commit"])
    return _stored_copy(model, scope, revision or fetched["commit"])


def _mark_filter_unknown(model: str, scope: str, commit: str) -> None:
    """Say that a fetched manifest's filter is unknown, not "none".

    A full download leaves no marker, so without this the two look alike. A
    marker that is already there is never replaced: one carrying
    ``allow_patterns`` is the recorded filter. A failed write costs only the
    node-marker fallback, never the manifest that was stored.
    """
    repo = str(store_marker_repo(model, scope, commit))
    try:
        if Path(hub_cache.marker_path(repo)).exists():
            return
        hub_cache.write_marker(
            repo,
            {
                "model": model,
                "revision": commit,
                "source": _FETCHED_SOURCE,
                "allow_patterns": None,
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning("could not record the fetched manifest's marker for %s", model)


def presence(
    model_id: str,
    nodes: list[str],
    ssh_user: str | None = None,
    timeout: int = CONTROL_COMMAND_TIMEOUT,
    client: SSHClient | None = None,
    revision: str | None = None,
    deep: bool = False,
    services: Any | None = None,
) -> dict[str, Any]:
    """Report, per node, whether the model is absent, partial or verified.

    The old check ran ``test -d …/snapshots`` and called a hit "present". That
    directory exists after a transfer that copied no symlinks, after one that
    copied symlinks but no blobs, and after one that truncated every file, so
    "present" meant nothing.

    What replaced it shipped ``hub_cache.py`` to each node over SSH and ran it
    there — a second copy of the verifier on a machine that may not have the
    interpreter for it, and an SSH login per question. The node now *lists* its
    snapshot through its own agent, and the verdict is reached here, against
    the manifest this side already holds. One verifier, one transport.
    """
    repo_path = local_repo_path(model_id)
    local_report = hub_cache.verify_snapshot(str(repo_path), revision, deep=deep)
    commit = local_report.get("revision")
    require_manifest = local_report["evidence"] in (
        hub_cache.EVIDENCE_MANIFEST,
        hub_cache.EVIDENCE_HASHES,
    )
    manifest = hub_cache.read_manifest(str(repo_path), str(commit)) if commit else None
    # What a filtered download fetched here is what replication shipped there,
    # so the filter this side knows (its own report, or the store's marker for
    # a copy downloaded on the node) is the expectation. Only when this side
    # knows nothing of the filter — a manifest fetched for a standby with an
    # empty store — does the node's own marker, which the listing carries,
    # narrow it; a full copy known here keeps judging the node against the
    # full manifest.
    allow_patterns = local_report.get("allow_patterns")
    if allow_patterns is None and commit:
        # The report names the filter only when it had a manifest to narrow.
        # The marker beside the copy records it either way, for this revision.
        allow_patterns = hub_cache.marker_patterns(
            hub_cache.read_marker(str(repo_path)), str(commit)
        )
    local = (commit, manifest, require_manifest, allow_patterns)
    seen: dict[str, str] = {}
    # Where the *node* keeps it: ``~/…`` when this machine's cache is under its
    # home, so a node with another home still finds what it downloaded.
    resolve = _node_services(services)

    def _one(node: str) -> dict[str, Any]:
        from spark_pulse import tools

        commit, manifest, require_manifest, allow_patterns = local
        filter_unknown = False
        # The revision to judge the node by: the one asked for, else the one
        # this machine holds. A copy here whose manifest is not in the cache
        # (a filtered download leaves none) still says which revision the
        # nodes were sent; without it the store and the hub are asked for
        # ``main``, and a repository that has moved since is then judged by a
        # revision no machine holds.
        held = revision or (str(commit) if commit else None)
        # The filter this machine knows is the expectation there too; a
        # manifest read from the store or fetched for the node must not
        # replace it with "unknown".
        known_patterns = allow_patterns
        if commit is None or manifest is None:
            # No copy on this machine: a model downloaded onto this node (#287)
            # left its manifest and marker in the store, keyed by the node.
            scope = _scope_of(node)
            found = _stored_copy(model_id, scope, held)
            if found is not None:
                commit, manifest, allow_patterns = found
                if known_patterns is not None:
                    allow_patterns = known_patterns
            elif held and commit:
                # Held here at a revision this node's store has no manifest
                # for: the one stored for another copy is the same file list.
                manifest = _stored_manifest_of(model_id, held)
            # Nothing stored: the copy is unverifiable, never judged against
            # nothing, and the hub is not asked until a node shows it has files.
            require_manifest = True
        if commit:
            seen[node] = str(commit)
        remote_dir = node_repo_dir(model_id, node)
        try:
            service = resolve(
                tools.node_service.node_for(node, ssh_user=ssh_user or "")
            )
            listing = service.list_snapshot(remote_dir, str(commit or ""), deep)
        except Exception as exc:  # noqa: BLE001 — a node that cannot be asked
            return _presence_entry(node, None, error=str(exc)[:500])
        if (commit is None or manifest is None) and _listed_files(listing):
            found = _fetch_manifest_once(model_id, _scope_of(node), held)
            if found is not None:
                commit, manifest, allow_patterns = found
                if known_patterns is not None:
                    allow_patterns = known_patterns
                seen[node] = str(commit)
        if commit and manifest is not None and (local[0] is None or local[1] is None):
            filter_unknown = _filter_unknown(model_id, _scope_of(node), str(commit))
        if filter_unknown and allow_patterns is None:
            # This side only fetched the manifest and cannot know the filter;
            # the node's own marker still says which files it was narrowed to.
            allow_patterns = _node_marker_patterns(
                getattr(listing, "marker_json", ""), listing.revision or commit
            )
        report = hub_cache.verify_listing(
            _listed_files(listing),
            commit=listing.revision or str(commit or ""),
            present=bool(listing.present),
            manifest=manifest,
            deep=deep,
            require_manifest=require_manifest,
            allow_patterns=allow_patterns,
        )
        return _presence_entry(node, report, in_flight=_in_flight_of(listing))

    results: list[dict[str, Any]] = []
    if nodes:
        with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
            results = list(pool.map(_one, nodes))
    return {
        "model": model_id,
        "revision": local[0] or next(iter(seen.values()), None),
        # ``local`` stays a bool for callers that only ask "is it here", but it
        # is now the verified verdict rather than a directory listing.
        "local": local_report["state"] == hub_cache.STATE_VERIFIED,
        "local_state": local_report["state"],
        # A deliberately narrowed download is verified, and says which files
        # it was narrowed to — never "partial" for the ones nobody asked for.
        "local_filtered": bool(local_report.get("filtered")),
        "local_report": local_report,
        "nodes": results,
    }


def _node_marker_patterns(raw: str, commit: str | None) -> list[str] | None:
    """The filter a node's completion marker records, or ``None``.

    The marker is text a node sent: anything wrong with it (not JSON, nested
    until the parser gives up, the wrong shape) says nothing, the copy is
    judged against the whole revision, and one node's marker never fails
    presence for the others.
    """
    if not raw:
        return None
    try:
        return hub_cache.marker_patterns(json.loads(raw), commit)
    except Exception:  # noqa: BLE001 — RecursionError included
        return None


def _filter_unknown(model: str, scope: str, commit: str) -> bool:
    """Whether the stored copy's manifest was fetched, so its filter is unknown."""
    marker = hub_cache.read_marker(str(store_marker_repo(model, scope, commit)))
    return isinstance(marker, dict) and marker.get("source") == _FETCHED_SOURCE


def _listed_files(listing: Any) -> list[dict[str, Any]]:
    """A ``SnapshotListing`` as the plain dicts ``hub_cache`` reads.

    ``hub_cache`` imports nothing from this package and knows nothing about
    protobuf — that is what lets it be a standalone script — so the shape
    crosses here rather than there.
    """
    return [
        {
            "path": entry.path,
            "size": entry.size_bytes,
            "sha256": entry.sha256,
            "is_symlink": entry.is_symlink,
            "resolved": entry.resolved,
        }
        for entry in listing.files
    ]


def _in_flight_of(listing: Any) -> int | None:
    """The bytes of partial files a node reports, or ``None`` when its agent does
    not say (unknown, never 0)."""
    try:
        if listing.HasField("incomplete_bytes"):
            return int(listing.incomplete_bytes)
    except (AttributeError, ValueError):
        pass
    return None


def _presence_entry(
    node: str,
    report: dict[str, Any] | None,
    error: str | None = None,
    in_flight: int | None = None,
) -> dict[str, Any]:
    """One node's presence row, in the three-state shape. ``incomplete_bytes``
    is the partial file being downloaded, ``None`` when unknown."""
    if report is None:
        return {
            "node": node,
            "state": hub_cache.STATE_ABSENT,
            "filtered": False,
            "present": False,
            "reason": "no verification report" if error is None else "",
            "revision": None,
            "bytes_present": 0,
            "bytes_expected": 0,
            "files_present": 0,
            "files_expected": 0,
            "missing": [],
            "missing_count": 0,
            "verified_at": None,
            "error": error,
            "incomplete_bytes": None,
        }
    state = report.get("state", hub_cache.STATE_ABSENT)
    return {
        "node": node,
        "incomplete_bytes": in_flight,
        "state": state,
        "filtered": bool(report.get("filtered")),
        # "Verified", never "a directory exists" — which is what the check
        # this replaced actually tested.
        "present": state == hub_cache.STATE_VERIFIED,
        "reason": report.get("reason", ""),
        "revision": report.get("revision"),
        "bytes_present": int(report.get("bytes_present") or 0),
        "bytes_expected": int(report.get("bytes_expected") or 0),
        "files_present": int(report.get("files_present") or 0),
        "files_expected": int(report.get("files_expected") or 0),
        "missing": list(report.get("missing") or []),
        "missing_count": int(report.get("missing_count") or 0),
        # When the check itself ran, for a node that passed it. This used to
        # come from a marker a replication wrote on the node, which said when
        # some earlier transfer proved the copy; the check now runs on every
        # ask, so the answer is the check that just happened.
        "verified_at": report.get("verified_at")
        or (report.get("checked_at") if state == hub_cache.STATE_VERIFIED else None),
        "error": error,
    }


# ── Worker credentials ───────────────────────────────────────────────────────

#: What a worker container is given once its weights are replicated. The token
#: is absent by construction and the hub is switched off, so a worker that is
#: somehow missing a file fails loudly instead of quietly downloading it again
#: over the uplink — with no credential, from a gated repo, on every node.
OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}

#: Credentials that must never reach a worker node.
TOKEN_ENV_KEYS = ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACEHUB_API_TOKEN")


def worker_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip the hub token from a worker's environment and pin it offline.

    The control node holds the token and downloads once; a node holds files.
    A gated model resolves out of a local cache with no credential at all,
    which is the property that makes fetch-once distribution work end to end —
    so the token has no reason to be on a worker, and being offline means it
    can never be asked for one.
    """
    out = dict(env or {})
    for key in TOKEN_ENV_KEYS:
        out.pop(key, None)
    out.update(OFFLINE_ENV)
    return out


# ── Deletion ─────────────────────────────────────────────────────────────────


def delete_model(
    model_id: str,
    nodes: list[str] | None = None,
    revision: str | None = None,
    services: Any | None = None,
) -> dict[str, Any]:
    """Delete a cached model, here and on whichever nodes were named.

    A 26 GB model replicated to four Sparks used to be deleted from one of
    them, and the page then said it was gone. Every node is asked through its
    own agent — including this one, which is why there is no ``shutil.rmtree``
    left here — and each answers for itself: removed or not, and how much it
    freed.

    Naming no revision takes the whole repository, which is what an operator
    clearing a model means. Naming one leaves the blobs alone, because they
    are shared with the revisions that stay.
    """
    from spark_pulse.tools import repo_locks

    # Held for the whole deletion: a copy or a narrowing of this repository
    # that is running is refused rather than waited on, and what reads it is
    # one answer shared with narrowing (:func:`repo_locks.runs_reading`).
    with repo_locks.exclusive_for_deletion(model_id):
        return _delete_model(model_id, nodes, revision, services)


def _delete_model(
    model_id: str,
    nodes: list[str] | None,
    revision: str | None,
    services: Any | None,
) -> dict[str, Any]:
    from spark_pulse import tools

    repo_path = local_repo_path(model_id)
    local_present = repo_path.is_dir()
    if not local_present and not nodes:
        raise ValueError(f"Model not in local cache: {model_id}")

    resolve = _node_services(services)
    targets: list[tuple[str, Any]] = [("", tools.node_service.control_node())]
    for address in nodes or []:
        if tools.node_service.is_local_address(address):
            continue
        targets.append((address, tools.node_service.node_for(address)))

    def _one(target: tuple[str, Any]) -> dict[str, Any]:
        address, node = target
        try:
            removal = resolve(node).remove_snapshot(
                node_repo_dir(model_id, address) if address else str(repo_path),
                revision or "",
            )
        except Exception as exc:  # noqa: BLE001 — a node that cannot be asked
            return {
                "node": address,
                "removed": False,
                "freed_bytes": 0,
                "left_behind": "",
                "error": _repo_refusal(str(exc))[:500],
            }
        return {
            "node": address,
            "removed": bool(removal.removed),
            "freed_bytes": int(removal.freed_bytes),
            "left_behind": str(getattr(removal, "left_behind", "") or ""),
            "error": None,
        }

    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        answers = list(pool.map(_one, targets))

    result = {
        "deleted": model_id,
        "path": str(repo_path),
        "freed_bytes": sum(a["freed_bytes"] for a in answers),
        "nodes": answers,
    }
    publish_event(EVENT_DELETED, model_id, result)
    return result


# ── Narrowing a model to the files a run still reads ─────────────────────────

NARROW_NARROWED = "narrowed"
NARROW_UNCHANGED = "unchanged"
NARROW_SKIPPED = "skipped"
NARROW_FAILED = "failed"
#: No copy of the model there at all: nothing to narrow and nothing to warn of.
NARROW_ABSENT = "absent"

#: What an agent lists in ``NodeFacts.capabilities`` when it answers
#: ``PruneSnapshot``.
CAP_PRUNE_SNAPSHOT = "prune_snapshot"


def _same_filter(recorded: list[str] | None, patterns: list[str]) -> bool:
    return recorded is not None and sorted(set(recorded)) == sorted(set(patterns))


def _narrow_row(node: str, state: str, reason: str = "", **fields: Any) -> dict:
    return {
        "node": node,
        "state": state,
        "reason": reason,
        "freed_bytes": 0,
        "files_removed": 0,
        **fields,
    }


def narrow_model(
    model_id: str,
    patterns: list[str],
    nodes: list[str] | None = None,
    revision: str | None = None,
    ssh_user: str | None = None,
    services: Any | None = None,
    proceed: Callable[[], str | None] | None = None,
    notify: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Delete the files of one revision that match none of ``patterns``.

    For a model whose engine reads its large files once (it writes its own
    weight file from them at a node's first start): the copy here, and the
    copy on each node named, is cut down to the files the patterns admit and
    the filter is recorded on the copy's marker exactly as a filtered download
    records its own, so the verifier, presence and replication go on calling
    the copy ``verified``.

    Nothing is deleted from a copy unless every one of these holds, and each
    refusal is a ``skipped`` row saying which did not:

    * the patterns admit at least one file of the revision;
    * the copy verifies against its manifest, whole or by the filter its own
      marker records, and that set contains every file the patterns admit;
    * no download of the model is running;
    * ``proceed()``, asked before each copy is touched, names no reason to
      stop.

    **Here** the files are removed by :func:`hub_cache.narrow_snapshot`. **On
    a node** its agent does the same to its own copy (``PruneSnapshot``): it
    is sent the exact paths to keep, resolved here from the patterns against
    the manifest, and the marker to record; it writes the marker, unlinks the
    revision's other entries and removes the blobs no revision still links. A
    node whose agent is older than that operation is skipped and says so.

    Which revision, and by which manifest: this machine's copy when it holds
    one (the revision its ``refs/main`` names), and then a node is touched
    only when that copy was narrowed, because presence judges the nodes by
    this copy's filter. When this machine holds no copy, each node is judged
    by the manifest kept for it in the store (a model downloaded on the
    node), and a node with none is skipped: nothing would say which files
    the patterns keep.

    A copy whose marker already names this filter for this revision is
    ``unchanged`` and costs one marker read here, one listing on a node.

    ``notify(event, row)`` is called with ``started`` just before a copy is
    touched and ``finished`` when it has been. Returns ``{model, revision,
    patterns, copies, freed_bytes}``, a row per copy, this machine's first
    with ``node: ""``. Never raises for a copy that could not be narrowed.
    """
    patterns = [str(p) for p in patterns or [] if str(p).strip()]
    result: dict[str, Any] = {
        "model": model_id,
        "revision": None,
        "patterns": patterns,
        "copies": [],
        "freed_bytes": 0,
    }
    peers = _narrow_peers(nodes)

    def _finish() -> dict[str, Any]:
        result["freed_bytes"] = sum(int(r["freed_bytes"]) for r in result["copies"])
        return result

    def _skip_all(reason: str) -> dict[str, Any]:
        result["copies"] = [
            _narrow_row(node, NARROW_SKIPPED, reason) for node in ["", *peers]
        ]
        return _finish()

    if not patterns:
        return _skip_all("no patterns were given")
    running = _active_downloads_for(model_id)
    if running:
        return _skip_all(f"download {running[0].get('id')} of it is still running")

    local, commit, manifest, _keep = _narrow_local(
        model_id, patterns, revision, proceed, notify
    )
    result["revision"] = commit
    result["copies"].append(local)
    if local["state"] in (NARROW_SKIPPED, NARROW_FAILED):
        # Presence judges a node by the copy here: narrowing the nodes past a
        # copy that stayed as it was would make each of them read partial and
        # be sent the wider set again at the next deploy.
        why = (
            f"the copy on the control node was not narrowed ({local['reason']}), "
            "and the nodes' copies are judged by that one"
        )
        result["copies"].extend(_narrow_row(n, NARROW_SKIPPED, why) for n in peers)
        return _finish()
    here = (commit, manifest) if local["state"] != NARROW_ABSENT else None
    resolve = _node_services(services)
    for node in peers:
        try:
            row = _narrow_node(
                model_id, node, patterns, here, revision, resolve, proceed, notify
            )
        except LeadershipError:
            raise
        except Exception as exc:  # noqa: BLE001 — one node never fails the rest
            row = _narrow_row(node, NARROW_FAILED, _scrub_error(exc))
        result["copies"].append(row)
        if result["revision"] is None and row.get("revision"):
            result["revision"] = row["revision"]
    return _finish()


def _narrow_peers(nodes: list[str] | None) -> list[str]:
    """The nodes named, without this machine and without repeats."""
    from spark_pulse import tools

    peers: list[str] = []
    for node in nodes or []:
        node = str(node or "").strip()
        if not node or node in peers:
            continue
        try:
            if tools.node_service.is_local_address(node):
                continue
        except Exception:  # noqa: BLE001 — cannot tell: a peer, and asked
            pass
        peers.append(node)
    return peers


def _narrow_local(
    model_id: str,
    patterns: list[str],
    revision: str | None,
    proceed: Callable[[], str | None] | None,
    notify: Callable[[str, dict[str, Any]], None] | None,
) -> tuple[
    dict[str, Any],
    str | None,
    dict[str, dict[str, Any]] | None,
    dict[str, dict[str, Any]] | None,
]:
    """Narrow this machine's copy. ``(row, commit, manifest, kept files)``."""
    repo = str(local_repo_path(model_id))
    if not os.path.isdir(repo):
        return _narrow_row("", NARROW_ABSENT), None, None, None
    commit = hub_cache.resolve_commit(repo, revision)
    if commit is None:
        row = _narrow_row(
            "", NARROW_SKIPPED, "which revision the copy holds could not be told"
        )
        return row, None, None, None
    manifest, in_entry = _narrow_manifest(model_id, repo, commit)
    if manifest is None:
        row = _narrow_row(
            "",
            NARROW_SKIPPED,
            f"no manifest for {commit} is held, in the copy or in the control "
            "plane's own store, so nothing says which files the patterns keep",
        )
        return row, commit, None, None
    keep = hub_cache.filter_manifest(manifest, patterns)
    if not keep:
        row = _narrow_row("", NARROW_SKIPPED, _no_match(patterns, commit))
        return row, commit, manifest, None

    marker = hub_cache.read_marker(repo)
    interrupted = isinstance(marker, dict) and bool(
        marker.get(hub_cache.MARKER_NARROWING)
    )
    if (
        isinstance(marker, dict)
        and str(marker.get("revision") or "") == commit
        and _same_filter(hub_cache.marker_patterns(marker, commit), patterns)
        and not interrupted
    ):
        return _narrow_row("", NARROW_UNCHANGED), commit, manifest, keep

    recorded = hub_cache.marker_patterns(marker, commit)
    held, refusal = _held_files(
        manifest,
        keep,
        recorded,
        lambda allow: hub_cache.verify_against(
            repo, commit, manifest, allow_patterns=allow
        ),
    )
    if held is None:
        return _narrow_row("", NARROW_SKIPPED, refusal), commit, manifest, keep

    payload = _narrow_marker(
        model_id, commit, keep, patterns, hub_cache.EVIDENCE_MANIFEST
    )
    going = len(held) - len(keep)
    if not going and not interrupted:
        # Nothing to delete: the filter is recorded so the next start reads
        # one marker, and no event says a copy was narrowed.
        try:
            _keep_manifest(repo, commit, manifest, in_entry)
            hub_cache.write_marker(repo, payload)
        except OSError as exc:
            row = _narrow_row("", NARROW_FAILED, _scrub_error(exc))
            return row, commit, manifest, keep
        return _narrow_row("", NARROW_UNCHANGED), commit, manifest, keep

    reason = proceed() if proceed is not None else None
    if reason:
        return _narrow_row("", NARROW_SKIPPED, reason), commit, manifest, keep
    row = _narrow_row("", NARROW_NARROWED)
    if notify is not None:
        notify("started", dict(row, bytes_expected=_bytes_going(held, keep)))
    try:
        # The filter first: a copy interrupted between two files is then a
        # filtered copy with files left over, which the next run finishes,
        # and never a partial one.
        _keep_manifest(repo, commit, manifest, in_entry)
        hub_cache.write_marker(repo, {**payload, hub_cache.MARKER_NARROWING: True})
        removed = hub_cache.narrow_snapshot(repo, commit, set(keep))
        hub_cache.write_marker(repo, payload)
    except Exception as exc:  # noqa: BLE001 — the copy stays; the caller is told
        row = _narrow_row("", NARROW_FAILED, _scrub_error(exc))
    else:
        row["freed_bytes"] = int(removed["freed_bytes"])
        row["files_removed"] = len(removed["removed"])
        if removed["shared"]:
            row["reason"] = (
                f"{len(removed['shared'])} file(s) share their bytes with "
                "another revision, which keeps them"
            )
    if notify is not None:
        notify("finished", dict(row))
    return row, commit, manifest, keep


def _narrow_manifest(
    model_id: str, repo: str, commit: str
) -> tuple[dict[str, dict[str, Any]] | None, bool]:
    """``(manifest, whether the copy itself holds it)`` for this machine's copy.

    The copy's own ``trees/<commit>.json`` first. An older download, and a
    filtered one, left none there, while the control plane kept the same
    revision's manifest in its store (for this copy or for a node's): a
    manifest is the revision's file list whichever machine it was stored for
    (:func:`_stored_manifest_of`). The hub is never asked on the way to a
    deletion; with no manifest anywhere there is nothing to narrow by.
    """
    manifest = hub_cache.read_manifest(repo, commit)
    if manifest is not None:
        return manifest, True
    return _stored_manifest_of(model_id, commit), False


def _keep_manifest(
    repo: str, commit: str, manifest: dict[str, dict[str, Any]], in_entry: bool
) -> None:
    """Put the manifest a copy was narrowed by into the copy, when it had none.

    A narrowed copy is judged by its filter over its manifest from then on:
    by the verifier, by presence and by a pull to another node, all of which
    read ``trees/<commit>.json`` out of the entry. Written with the store's
    own writer, in the hub cache's format, before the marker.
    """
    if in_entry:
        return
    _write_manifest(
        Path(repo),
        commit,
        {"format_version": hub_cache.TREE_CACHE_FORMAT_VERSION, "files": manifest},
    )


def _held_files(
    manifest: dict[str, dict[str, Any]],
    keep: dict[str, dict[str, Any]],
    recorded: list[str] | None,
    verify: Callable[[list[str] | None], dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]] | None, str]:
    """``(the files a copy verifiably holds, "")``, or ``(None, why not)``.

    ``verify(filter)`` judges the copy against the manifest narrowed by a
    filter, ``None`` for the whole revision. The whole revision is asked
    first, whatever the copy's marker says: a marker can name a filter
    narrower than what is on disk (a one-file download made after the whole
    revision was already here), and such a copy is whole. Only when it is not
    whole does the marker's own filter decide, and then every file to keep has
    to be inside it.
    """
    whole = verify(None)
    if whole["state"] == hub_cache.STATE_VERIFIED:
        return manifest, ""
    if recorded is None:
        return None, (
            f"the copy is {whole['state']} ({whole['reason']}); only a "
            "verified copy is narrowed"
        )
    report = verify(recorded)
    if report["state"] != hub_cache.STATE_VERIFIED or not report.get("filtered"):
        return None, (
            f"the copy is {report['state']} ({report['reason']}); only a "
            "verified copy is narrowed"
        )
    held = hub_cache.filter_manifest(manifest, recorded)
    lacking = sorted(set(keep) - set(held))
    if lacking:
        return None, _filter_lacks(lacking)
    return held, ""


def _no_match(patterns: list[str], commit: str) -> str:
    return (
        f"the patterns ({', '.join(patterns)}) match no file of {commit}; "
        "nothing was deleted"
    )


def _filter_lacks(lacking: list[str]) -> str:
    return (
        f"the copy was made with a filter that leaves out {len(lacking)} "
        f"file(s) the patterns keep ({lacking[0]}); download the model "
        "again first"
    )


def _narrow_marker(
    model_id: str,
    commit: str,
    keep: dict[str, dict[str, Any]],
    patterns: list[str],
    evidence: str,
) -> dict[str, Any]:
    """The marker a narrowed copy carries: a filtered download's own, and a
    flag that says the files outside the filter were deleted, not skipped."""
    return {
        **hub_cache.marker_payload(
            model_id,
            commit,
            {
                "bytes_present": hub_cache.manifest_bytes(keep),
                "files_present": len(keep),
                "evidence": evidence,
            },
            source=_control_hostname(),
            allow_patterns=patterns,
        ),
        hub_cache.MARKER_NARROWED: True,
    }


def narrowed_to(model_id: str) -> list[str] | None:
    """The patterns the copy here was narrowed to by ``keep_after_start``.

    ``None`` when there is no copy, when it was never narrowed (a filtered
    download is not), or when its marker names another revision than the one
    the copy is at. One marker read; no node is asked.
    """
    repo = str(local_repo_path(model_id))
    if not os.path.isdir(repo):
        return None
    marker = hub_cache.read_marker(repo)
    if not isinstance(marker, dict) or not marker.get(hub_cache.MARKER_NARROWED):
        return None
    return hub_cache.marker_patterns(marker, hub_cache.resolve_commit(repo, None))


def _bytes_going(held: dict[str, dict[str, Any]], keep: dict[str, Any]) -> int:
    return hub_cache.manifest_bytes(held) - hub_cache.manifest_bytes(keep)


def _lacks_prune(node: str) -> bool:
    """Whether ``node``'s agent said which operations it answers, without this one.

    An agent that sent no list, or a node nothing is known about, is not
    judged here: it is asked, and an agent too old answers that it was sent
    nothing.
    """
    capabilities = list(getattr(_facts_of(node), "capabilities", None) or [])
    return bool(capabilities) and CAP_PRUNE_SNAPSHOT not in capabilities


def _agent_too_old(node: str) -> str:
    return (
        f"the agent on {node} is older than this control plane and cannot "
        "remove single files of a model; update the agent (Nodes, then "
        "Update agent) and the next start narrows its copy"
    )


def narrow_pending(
    model_id: str,
    patterns: list[str],
    revision: str | None = None,
) -> dict[str, Any]:
    """What narrowing this machine's copy would delete, touching nothing.

    ``{"pending": bool, "bytes": int | None}``: ``pending`` is false when the
    copy's marker already names this filter, and true otherwise, also when it
    cannot be told (no copy here, no manifest); ``bytes`` is how much the
    copy here would give back, ``None`` when unknown. A marker and a manifest
    read, nothing more, and no node is asked.
    """
    patterns = [str(p) for p in patterns or [] if str(p).strip()]
    unknown = {"pending": True, "bytes": None}
    repo = str(local_repo_path(model_id))
    if not patterns or not os.path.isdir(repo):
        return unknown
    commit = hub_cache.resolve_commit(repo, revision)
    manifest = _narrow_manifest(model_id, repo, commit)[0] if commit else None
    if commit is None or manifest is None:
        return unknown
    marker = hub_cache.read_marker(repo)
    recorded = hub_cache.marker_patterns(marker, commit)
    if _same_filter(recorded, patterns) and not (
        isinstance(marker, dict) and marker.get(hub_cache.MARKER_NARROWING)
    ):
        return {"pending": False, "bytes": 0}
    keep = hub_cache.filter_manifest(manifest, patterns)
    if not keep:
        return unknown
    held = hub_cache.filter_manifest(manifest, recorded) if recorded else manifest
    if set(keep) - set(held):
        # The marker names less than is to be kept: either it under-describes
        # a whole copy, which is what the figure assumes, or the narrowing
        # will be refused. The disk is not walked to tell a plan which.
        held = manifest
    return {"pending": True, "bytes": max(0, _bytes_going(held, keep))}


def _narrow_node(
    model_id: str,
    node: str,
    patterns: list[str],
    here: tuple[str | None, dict[str, dict[str, Any]] | None] | None,
    revision: str | None,
    resolve: Callable[[Any], Any],
    proceed: Callable[[], str | None] | None,
    notify: Callable[[str, dict[str, Any]], None] | None,
    ssh_user: str | None = None,
) -> dict[str, Any]:
    """Narrow one node's copy through its agent's ``PruneSnapshot``."""
    from spark_pulse import tools

    scope = _scope_of(node)
    stored = _stored_copy(model_id, scope, revision if here is None else here[0])
    stored_patterns: list[str] | None = None
    if here is not None:
        commit, manifest = here
    elif stored is not None:
        # No copy on this machine: a model downloaded on the node left its
        # manifest in the store, keyed by the node.
        commit, manifest, stored_patterns = stored
    else:
        return _narrow_row(
            node,
            NARROW_SKIPPED,
            "the control node holds no copy of it and no manifest was kept "
            "for this node's, so nothing says which files the patterns keep",
        )
    if not commit or manifest is None:
        return _narrow_row(
            node, NARROW_SKIPPED, "no manifest of the revision is held here"
        )
    keep = hub_cache.filter_manifest(manifest, patterns)
    if not keep:
        return _narrow_row(node, NARROW_SKIPPED, _no_match(patterns, commit))

    remote_dir = node_repo_dir(model_id, node)
    try:
        service = resolve(tools.node_service.node_for(node, ssh_user=ssh_user or ""))
        listing = service.list_snapshot(remote_dir, commit, False)
    except LeadershipError:
        raise
    except Exception as exc:  # noqa: BLE001 — a node that cannot be asked
        return _narrow_row(
            node, NARROW_SKIPPED, f"the node could not be asked ({_scrub_error(exc)})"
        )
    if not listing.present:
        return _narrow_row(node, NARROW_ABSENT, revision=commit)
    recorded = _node_marker_patterns(getattr(listing, "marker_json", ""), commit)
    files = _listed_files(listing)

    def _verify(allow: list[str] | None) -> dict[str, Any]:
        return hub_cache.verify_listing(
            files,
            commit=commit,
            present=True,
            manifest=manifest,
            require_manifest=True,
            allow_patterns=allow,
        )

    if _same_filter(recorded, patterns):
        # The agent writes the marker before the first file goes, so a marker
        # that already names this filter is also what a prune cut short leaves
        # (a crash, an error half way). The listing says which: files of the
        # manifest outside the filter are still there.
        leftovers = sorted(
            str(entry["path"])
            for entry in files
            if entry["path"] in manifest and entry["path"] not in keep
        )
        if not leftovers:
            return _narrow_row(node, NARROW_UNCHANGED, revision=commit)
        if _verify(patterns)["state"] != hub_cache.STATE_VERIFIED:
            return _narrow_row(
                node,
                NARROW_SKIPPED,
                "an earlier narrowing of this copy stopped half way and the "
                "files it keeps do not verify. Deleting the model from this "
                "node lets the next deploy send it the narrowed copy",
            )
        held: dict[str, dict[str, Any]] | None = {
            **keep,
            **{path: manifest[path] for path in leftovers},
        }
    else:
        filtered_by = recorded if recorded is not None else stored_patterns
        # The listing and the manifest decide, not the marker alone: a node
        # whose marker names a narrower filter while every file is there
        # holds the whole revision.
        held, refusal = _held_files(manifest, keep, filtered_by, _verify)
        if held is None:
            if "filter that leaves out" not in refusal:
                refusal += (
                    ". Deleting the model from this node lets the next deploy "
                    "send it the narrowed copy"
                )
            return _narrow_row(node, NARROW_SKIPPED, refusal)
        if len(held) == len(keep):
            return _narrow_row(node, NARROW_UNCHANGED, revision=commit)
    if _lacks_prune(node):
        return _narrow_row(node, NARROW_SKIPPED, _agent_too_old(node))
    reason = proceed() if proceed is not None else None
    if reason:
        return _narrow_row(node, NARROW_SKIPPED, reason)

    # The agent removes every entry it is not told to keep. A file the
    # manifest does not list is the operator's own, and is kept, as it is on
    # this machine.
    strays = [
        str(entry["path"])
        for entry in files
        if entry["path"] not in manifest and entry.get("resolved", True)
    ]
    payload = _narrow_marker(
        model_id, commit, keep, patterns, hub_cache.EVIDENCE_MANIFEST
    )
    row = _narrow_row(node, NARROW_NARROWED, revision=commit)
    if notify is not None:
        notify("started", dict(row, bytes_expected=_bytes_going(held, keep)))
    try:
        pruned = service.prune_snapshot(
            remote_dir,
            commit,
            sorted([*keep, *strays]),
            json.dumps(payload, sort_keys=True),
        )
    except LeadershipError:
        raise
    except Exception as exc:  # noqa: BLE001 — the agent refuses with nothing changed
        if agent_too_old(exc) or isinstance(exc, AttributeError):
            row = _narrow_row(node, NARROW_SKIPPED, _agent_too_old(node))
        else:
            row = _narrow_row(node, NARROW_FAILED, _scrub_error(exc))
    else:
        row["freed_bytes"] = int(pruned.freed_bytes)
        row["files_removed"] = int(pruned.files_removed)
        where = str(getattr(pruned, "resolved_path", "") or "")
        if where:
            row["reason"] = f"the node keeps this model at {where}"
        if stored is not None:
            # The filter this side judges the node by when it holds no copy.
            try:
                hub_cache.write_marker(
                    str(store_marker_repo(model_id, scope, commit)), payload
                )
            except OSError as exc:
                logger.warning(
                    "could not record the filter of %s on %s: %s", model_id, node, exc
                )
    if notify is not None:
        notify("finished", dict(row))
    return row
