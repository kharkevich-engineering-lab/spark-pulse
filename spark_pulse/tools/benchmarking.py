"""Benchmarking tools — measure a deployment and store the result.

A chat run is driven by llama-benchy. A run that serves pictures, clips or
embeddings is driven here, over its own HTTP API: the question for those is
how long one takes at stated settings, or how many texts a second, which no
token-generation tool answers. `DRIVERS` says which kind has a driver.

Benchmarks are tracked per recipe/model, enabling historical comparison
across different configurations and runs.
"""

from __future__ import annotations


import functools
import importlib.util
import json
import logging
import math
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from sqlalchemy import JSON, String, select
from sqlalchemy.orm import Mapped, mapped_column

from sqlalchemy.exc import IntegrityError

from spark_pulse.tools import leadership
from spark_pulse.logging_setup import warn_once
from spark_pulse.db import Base, is_done, mark_done_within, session_scope
from spark_pulse.tools import benchmark_figures

logger = logging.getLogger(__name__)

_BENCHMARKS_PATH = Path.home() / ".config" / "spark-pulse" / "benchmarks.json"
_BENCHMARKS_LOCK = FileLock(f"{_BENCHMARKS_PATH}.lock", timeout=30)
_RETENTION_DAYS = 90

#: A benchmark in one of these is being run (or about to be) by some process.
ACTIVE_STATUSES = frozenset({"running", "queued", "pending"})

#: How often the process running a benchmark says so, and how long a record
#: may stay silent before it is taken for one whose process is gone. The
#: silence is measured on the record, not on this process, so a second replica
#: or a restarted one reaches the same verdict about a benchmark it did not
#: start.
HEARTBEAT_SECONDS = 20.0
STALE_AFTER_SECONDS = 120.0
SWEEP_SECONDS = 60.0

#: What an operator reads on a benchmark a restart cut short.
INTERRUPTED_REASON = (
    "interrupted: the control plane stopped before this benchmark finished; "
    "start it again"
)


class BenchmarkBusy(RuntimeError):
    """Another benchmark is measuring the same run; a second would spoil both."""


def _alive_at(record: dict) -> datetime | None:
    """When a running benchmark was last known to be alive."""
    for key in ("heartbeat_at", "started_at"):
        raw = record.get(key)
        if not raw:
            continue
        try:
            at = datetime.fromisoformat(str(raw))
        except ValueError:
            continue
        return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return None


def is_stale(record: dict, *, now: datetime | None = None) -> bool:
    """An active benchmark whose process stopped reporting."""
    if str(record.get("status") or "") not in ACTIVE_STATUSES:
        return False
    at = _alive_at(record)
    if at is None:
        return True
    return ((now or datetime.now(timezone.utc)) - at).total_seconds() > (
        STALE_AFTER_SECONDS
    )


# ── In-memory cache ──────────────────────────────────────────────────────────

# Cached data: {benchmark_id: record}
_bench_cache: dict[str, dict] = {}
_bench_cache_lock = threading.RLock()  # Reentrant to allow nested lock acquisition
_bench_cache_dirty = True  # True when cache needs reload from disk


def _ensure_cache_loaded() -> None:
    """Load benchmarks from disk into memory if dirty."""
    global _bench_cache_dirty
    with _bench_cache_lock:
        if not _bench_cache_dirty:
            return
        data = _load()
        _bench_cache.clear()
        _bench_cache.update({b["benchmark_id"]: b for b in data})
        _bench_cache_dirty = False


def _reset_cache() -> None:
    """Reset the in-memory cache. Used by tests."""
    global _bench_cache, _bench_cache_dirty
    with _bench_cache_lock:
        _bench_cache.clear()
        _bench_cache_dirty = True


class _BenchmarkRow(Base):
    """One benchmark result."""

    __tablename__ = "benchmarks"

    benchmark_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    record: Mapped[dict] = mapped_column(JSON, default=dict)


#: Recorded once ``benchmarks.json`` has been imported. See the deployment
#: store for why this is a row rather than "are the tables empty".
_IMPORT_KEY = "benchmarks.imported_from_json"


def _migrate_from_json() -> None:
    if is_done(_IMPORT_KEY):
        return
    if not _BENCHMARKS_PATH.exists():
        return
    try:
        with open(_BENCHMARKS_PATH) as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(data, list):
        return
    # Marker and rows in one transaction, and ``get``-then-write rather than
    # ``merge`` (see the house rule in :mod:`spark_pulse.db`). Marking in its
    # own transaction leaves a window in which the marker says the file was
    # taken while none of it was — and the marker is what stops it being
    # retried, so the file would be discarded for good.
    try:
        with session_scope() as db:
            if not mark_done_within(db, _IMPORT_KEY):
                return
            for record in data:
                if not (isinstance(record, dict) and record.get("benchmark_id")):
                    continue
                key = str(record["benchmark_id"])
                row = db.get(_BenchmarkRow, key)
                if row is None:
                    db.add(_BenchmarkRow(benchmark_id=key, record=record))
                else:
                    _apply(row, record)
    except IntegrityError:
        # Another instance claimed the import between our read and our insert.
        # Our whole transaction rolled back; theirs stands.
        return


def _apply(row: _BenchmarkRow, record: dict) -> bool:
    """Copy ``record`` onto an existing row; ``False`` if nothing differed.

    Assigning an equal-but-distinct dict to a JSON column still marks the
    attribute dirty, so without this comparison a whole-set save that changed
    one benchmark emits an UPDATE for every other one — on PostgreSQL a dead
    tuple and a WAL record per untouched benchmark, on every backend a write
    that grows with the size of the history rather than the size of the change.
    """
    if row.record == record:
        return False
    row.record = record
    return True


def _transaction(*, timeout: float | None = None) -> AbstractContextManager[Any]:
    """Serialise a read-modify-write of the benchmark set.

    Every caller that reads records, changes them and writes them back holds
    this for the whole sequence — not merely around the write, which is where
    the transaction already is. A single write being one transaction is a
    different guarantee and not the one that was missing: two callers that
    each *load, change, save* still lose one of the changes, because the
    second writes back a list it read before the first landed. The whole-set
    path makes that worse than a lost field — it deletes every row absent from
    the list it loaded, so a benchmark created while it was running is not
    stale, it is gone. The per-row writers take the same lock for exactly that
    reason.

    ``_BENCHMARKS_LOCK`` rather than a mutex because it is the one of the two
    that also holds when a second process — a CLI invocation beside the
    server — writes the same database. ``filelock`` counts acquisitions per
    thread, so it is reentrant for the helpers that call one another and still
    exclusive between threads.

    ``timeout`` overrides the lock's own for one acquisition; ``0`` means
    "take it or raise", which is how a read path declines to wait behind a
    writer. No caller holds it across a benchmark run.
    """
    if timeout is None:
        return _BENCHMARKS_LOCK
    return _BENCHMARKS_LOCK.acquire(timeout=timeout)


# ── The whole set ────────────────────────────────────────────────────────────


def _load() -> list[dict]:
    """Every stored record.

    Ordered by id, so the sequence is the same on both backends. Without an
    ``ORDER BY`` a row order is whatever the storage engine last did to the
    heap, which is not a property to let ``list_benchmarks``' tie-breaking
    depend on.
    """
    _migrate_from_json()
    with session_scope() as db:
        rows = db.execute(select(_BenchmarkRow).order_by(_BenchmarkRow.benchmark_id))
        return [dict(row.record) for row in rows.scalars()]


def _save(data: list[dict]) -> None:
    """Replace the whole set, in one transaction.

    Kept because callers still hold the whole list, and because "the set is
    now exactly this" — records absent from ``data`` are removed — is a
    guarantee :func:`_upsert_row` deliberately does not make. What it no
    longer does is *write* the whole set: only rows that actually differ are
    updated, so saving a list in which one benchmark changed costs one row
    rather than the table.
    """
    wanted = {
        str(r["benchmark_id"]): r
        for r in data
        if isinstance(r, dict) and r.get("benchmark_id")
    }
    with _transaction():
        # Before the write, not after: an import that ran later would merge
        # the old JSON file back in and resurrect every record this save had
        # just removed.
        _migrate_from_json()
        with session_scope() as db:
            stored = {
                row.benchmark_id: row
                for row in db.execute(select(_BenchmarkRow)).scalars()
            }
            for benchmark_id, row in stored.items():
                if benchmark_id not in wanted:
                    db.delete(row)
            for benchmark_id, record in wanted.items():
                row = stored.get(benchmark_id)
                if row is None:
                    db.add(_BenchmarkRow(benchmark_id=benchmark_id, record=record))
                else:
                    _apply(row, record)


@contextmanager
def _atomic_benchmarks():
    """Context manager for atomic read-modify-write of the whole benchmark set."""
    global _bench_cache_dirty
    with _transaction():
        data = _load()
        yield data
        _save(data)
        _bench_cache_dirty = True


# ── One row at a time ────────────────────────────────────────────────────────
#
# Everything above treats the benchmark history as one value. That is the right
# shape for a caller that genuinely rewrote it, and the wrong one for the case
# that dominates here: one benchmark being created, and that same benchmark
# finishing. Rewriting ninety days of history to record either is what these
# replace.


def _get_row(benchmark_id: str) -> dict | None:
    """One record by id, read by primary key rather than by loading the table."""
    _migrate_from_json()
    with session_scope() as db:
        row = db.get(_BenchmarkRow, benchmark_id)
        return dict(row.record) if row is not None else None


def _upsert_row(record: dict) -> None:
    """Store one record, leaving every other row exactly as it was.

    Unlike :func:`_save` this never deletes: a benchmark this call was not
    given is one it has no opinion about, not one to remove. That difference
    is the point — it is what makes the write safe to issue from a caller that
    never loaded the rest of the history.
    """
    benchmark_id = str(record.get("benchmark_id") or "")
    if not benchmark_id:
        # ``_save`` skips these silently because in a whole set they are
        # noise. A per-row write of one is a caller bug that would otherwise
        # look like a successful write and lose the record.
        raise ValueError("a benchmark record needs a benchmark_id to be stored")
    with _transaction():
        _migrate_from_json()
        with session_scope() as db:
            row = db.get(_BenchmarkRow, benchmark_id)
            if row is None:
                db.add(_BenchmarkRow(benchmark_id=benchmark_id, record=record))
            else:
                _apply(row, record)


def _delete_row(benchmark_id: str, *, timeout: float | None = None) -> bool:
    """Drop one record. ``False`` when there was nothing to drop.

    Naming the row is what lets retention express "delete this expired one"
    instead of "the set is now these other forty", which would also delete
    whatever was created while it was deciding.

    ``timeout=0`` asks for the lock without waiting, and raises
    ``filelock.Timeout`` rather than blocking — which is what a *read* path
    wants: housekeeping is not worth waiting for.
    """
    with _transaction(timeout=timeout):
        _migrate_from_json()
        with session_scope() as db:
            row = db.get(_BenchmarkRow, benchmark_id)
            if row is None:
                return False
            db.delete(row)
            return True


def _cache_put(record: dict) -> None:
    """Keep the point-read cache in step with a single-row write.

    Marking the whole cache dirty would also be correct, and is what the
    whole-set path does — but then the next ``get_benchmark`` reloads every
    benchmark in order to learn about one, which is the cost the per-row write
    exists to avoid. A cache that has never been loaded is left dirty: there is
    nothing yet to keep in step.
    """
    with _bench_cache_lock:
        if not _bench_cache_dirty:
            _bench_cache[str(record["benchmark_id"])] = record


def _purge_expired(data: list[dict]) -> list[dict]:
    if not data:
        return []
    cutoff = datetime.now(timezone.utc).timestamp() - _RETENTION_DAYS * 86400
    before = len(data)
    data = [
        b for b in data if datetime.fromisoformat(b["started_at"]).timestamp() > cutoff
    ]
    purged = before - len(data)
    if purged > 0:
        logger.info(
            "Purged %d expired benchmark records (>%d days old)",
            purged,
            _RETENTION_DAYS,
        )
    return data


def create_benchmark(
    deployment_id: str,
    params: dict | None = None,
    recipe_id: str = "",
    recipe_name: str = "",
) -> dict:
    """Create a benchmark record with status='running' and persist it."""
    benchmark_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    record: dict = {
        "benchmark_id": benchmark_id,
        "deployment_id": deployment_id,
        "recipe_id": recipe_id,
        "recipe_name": recipe_name,
        "status": "running",
        "started_at": now,
        "completed_at": None,
        "params": params or {},
        "results": None,
    }

    # One insert. Appending to the loaded list and saving it back would have
    # rewritten every benchmark ever run to record this one starting. The
    # check for a benchmark already measuring this run is in the same
    # transaction as the insert, so two requests cannot both pass it.
    with _transaction():
        for other in _load():
            if (
                other.get("deployment_id") == deployment_id
                and other.get("status") in ACTIVE_STATUSES
                and not is_stale(other)
            ):
                raise BenchmarkBusy(
                    f"benchmark {other['benchmark_id']} is still measuring run "
                    f"{deployment_id}; wait for it to finish, then start another"
                )
        _upsert_row(record)
    _cache_put(record)
    logger.info(
        "Created benchmark %s for deployment %s (recipe: %s)",
        benchmark_id,
        deployment_id,
        recipe_name,
    )

    return record


def _beat(benchmark_id: str) -> None:
    """Say, on the record, that its benchmark is still being run."""
    with _transaction():
        record = _get_row(benchmark_id)
        if record is None or record.get("status") not in ACTIVE_STATUSES:
            return
        record["heartbeat_at"] = datetime.now(timezone.utc).isoformat()
        _upsert_row(record)
        _cache_put(record)


class _Heartbeat:
    """Keeps a running benchmark's record fresh from a thread of its own."""

    def __init__(self, benchmark_id: str) -> None:
        self._id = benchmark_id
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"benchmark-beat-{benchmark_id[:8]}", daemon=True
        )

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            try:
                _beat(self._id)
            except Exception as exc:  # noqa: BLE001 — a missed beat is not a failure
                logger.debug("benchmark %s heartbeat failed: %s", self._id, exc)

    def __enter__(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def execute_benchmark(benchmark_id: str) -> None:
    """Load a 'running' benchmark record, run its kind's driver, and update its status.

    The node rank zero is sampled while the driver runs, whatever the kind: see
    `_host_figures` for what is added to the results.

    The store's lock is held only for each read and write, never across the
    run: a benchmark takes minutes, and holding it made every other read and
    write of the history wait out the run and then fail. What the lock used to
    prevent is kept by other means. A second benchmark on the same run is
    refused when it is created (`BenchmarkBusy`), and the record is written
    back as a field-level update of the row as it is then, and only if it still
    exists, so a delete or a retention purge during the run is not undone.
    """
    logger.info("Executing benchmark %s", benchmark_id)

    with _transaction():
        record = _get_row(benchmark_id)
        if record is None:
            logger.warning("Benchmark %s not found for execution", benchmark_id)
            return
        record["status"] = "running"
        record["heartbeat_at"] = datetime.now(timezone.utc).isoformat()
        _upsert_row(record)
        _cache_put(record)

    params = record.get("params", {})
    outcome: dict[str, Any]
    with _Heartbeat(benchmark_id):
        try:
            # A kind with no driver is refused by the router before a record
            # exists; one that reaches here anyway fails with the same words.
            kind = _kind_of(record)
            driver = DRIVERS.get(kind)
            if driver is None:
                raise RuntimeError(no_driver_reason(kind))
            deployment = _deployment_of(record)
            with _HostSampler(_head_node(deployment)) as host:
                bench_results = driver(record, params)
            # Chat results never named their kind; the page sorts by it now.
            bench_results.setdefault("kind", kind)
            # What the run was: the engine and how many nodes, so a result can
            # be told from the same recipe on another engine or another
            # cluster size, and compared with its own kind. Left out when the
            # run's record does not say.
            for fact, value in benchmark_figures.run_facts(deployment).items():
                bench_results.setdefault(fact, value)
            bench_results.update(_host_figures(host, bench_results, kind))
            bench_results["ready_seconds"] = _ready_seconds(deployment)
            outcome = {"status": "completed", "results": bench_results}
            logger.info("Benchmark %s completed successfully", benchmark_id)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as e:
            outcome = {"status": "error", "results": {"error": str(e)}}
            logger.error("Benchmark %s failed: %s", benchmark_id, e)

    with _transaction():
        current = _get_row(benchmark_id)
        if current is None:
            logger.info("Benchmark %s was removed while it ran", benchmark_id)
            return
        current.update(outcome)
        current["completed_at"] = datetime.now(timezone.utc).isoformat()
        current.pop("heartbeat_at", None)
        # How far it was is of a running benchmark only.
        current.pop("progress", None)
        _upsert_row(current)
        _cache_put(current)


def sweep_interrupted() -> int:
    """Mark benchmarks whose process is gone as failed; the number marked.

    A restart leaves records `running` that nothing will finish, and a
    running record cannot be deleted. Only a record that has been silent past
    `STALE_AFTER_SECONDS` is touched, so a benchmark another live process is
    running is left alone, and the verdict is re-read under the lock.
    """
    marked = 0
    for record in _load():
        if not is_stale(record):
            continue
        with _transaction():
            current = _get_row(record["benchmark_id"])
            if current is None or not is_stale(current):
                continue
            current["status"] = "error"
            current["completed_at"] = datetime.now(timezone.utc).isoformat()
            current["results"] = {"error": INTERRUPTED_REASON}
            current.pop("heartbeat_at", None)
            current.pop("progress", None)
            _upsert_row(current)
            _cache_put(current)
            marked += 1
    if marked:
        logger.warning("Marked %d interrupted benchmark(s) as failed", marked)
    return marked


_sweeper_stop: threading.Event | None = None
_sweeper_thread: threading.Thread | None = None
_sweeper_lock = threading.Lock()


def _sweep_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            sweep_interrupted()
            leadership.loop_pass("benchmark-sweeper")
        except Exception as exc:  # noqa: BLE001 — try again next round
            leadership.loop_failed("benchmark-sweeper", exc)
            warn_once(
                logger,
                ("sweep", "benchmark-sweeper", type(exc).__name__),
                "benchmark sweep failed: %s",
                exc,
            )
        stop.wait(SWEEP_SECONDS)


def start_sweeper() -> None:
    """Leader loop: now and every minute, fail the benchmarks nothing runs."""
    global _sweeper_stop, _sweeper_thread
    with _sweeper_lock:
        if _sweeper_thread is not None and _sweeper_thread.is_alive():
            return
        _sweeper_stop = threading.Event()
        _sweeper_thread = threading.Thread(
            target=_sweep_loop,
            args=(_sweeper_stop,),
            name="benchmark-sweeper",
            daemon=True,
        )
        _sweeper_thread.start()


def stop_sweeper() -> None:
    global _sweeper_stop, _sweeper_thread
    with _sweeper_lock:
        stop, thread = _sweeper_stop, _sweeper_thread
        _sweeper_stop = _sweeper_thread = None
    if stop is not None:
        stop.set()
    if thread is not None:
        thread.join(timeout=5)


# ── What the node did meanwhile ──────────────────────────────────────────────

#: How often the node is asked what it is doing while a benchmark runs. One
#: reading is one `GetNodeStats` on the node's agent; a second is short enough
#: that a batch of embeddings is seen at all and long enough to cost nothing.
HOST_SAMPLE_SECONDS = 1.0

#: What `gpu_energy_wh_per_item` is energy for, by kind. A chat benchmark is
#: one item: llama-benchy's report carries rates, not a count of generated
#: tokens, so energy per thousand tokens would be a guess.
ENERGY_ITEM = {
    "image": "picture",
    "video": "clip",
    "embedding": "request",
    "speech": "request",
    "transcription": "request",
    "music": "track",
    "decision": "question",
}

#: Fewer readings than this say nothing about how busy the GPU was or what it
#: drew: one reading of a benchmark that lasted a second is the moment before
#: the work or after it (a GB10 read 0% and 12 W under an embedding model that
#: was answering 320 texts a second). Memory is a level, not a rate, and one
#: reading of it stands.
MIN_HOST_SAMPLES = 3


def _deployment_of(record: dict) -> dict:
    """The run a benchmark names, or nothing: a measurement never fails for it."""
    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    try:
        found = tools.deploy_dispatch.get_deployment(record.get("deployment_id", ""))
    except Exception:  # noqa: BLE001
        return {}
    return found if isinstance(found, dict) else {}


def _head_node(deployment: dict) -> str:
    """The address of the node rank zero is on; empty when it is this machine.

    The same reading of the record as `readiness.api_host_of`, which the
    drivers dial: the node sampled is the node asked.
    """
    ranks = [r for r in (deployment.get("ranks") or []) if isinstance(r, dict)]
    head = next((r for r in ranks if r.get("is_head")), ranks[0] if ranks else {})
    nodes = deployment.get("nodes") or []
    return str(head.get("node") or (nodes[0] if nodes else "") or "")


def _read_host(address: str) -> dict[str, float | None] | None:
    """One reading of the node at ``address``, through that node's agent.

    Megabytes of memory the node has given out (total less available — on a
    GB10 the pool is unified and this is the only memory figure there is),
    how busy its GPUs are, what they draw, and GPU memory where a card
    reports it. ``None`` when the node cannot be asked; a figure the node
    does not report is ``None`` in the reading.
    """
    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    service = tools.node_service
    node = service.node_for(address) if address else service.control_node()
    block = tools.node_stats.for_node(node)
    if not block.get("reachable"):
        return None
    cpu = block.get("cpu") or {}
    gpus = block.get("gpu") or []
    busy = [g["utilization"] for g in gpus if g.get("utilization") is not None]
    power = [g["power_draw"] for g in gpus if g.get("power_draw") is not None]
    held = [g["memory_used"] for g in gpus if g.get("memory_supported")]
    if not held:
        # A GB10's card reports no memory of its own (the pool is unified);
        # what its processes hold is the GPU memory there is to read.
        held = [
            p["used_memory"]
            for p in block.get("processes") or []
            if p.get("used_memory") is not None
        ]
    total = cpu.get("total") or 0
    return {
        "memory_mib": float(total - (cpu.get("available") or 0)) if total else None,
        "gpu_utilization": sum(busy) / len(busy) if busy else None,
        "gpu_power_w": float(sum(power)) if power else None,
        "gpu_memory_mib": float(sum(held)) if held else None,
    }


class _HostSampler:
    """Readings of one node for as long as the ``with`` block runs.

    ``before`` is read on entry, before the driver sends anything; ``samples``
    are read by a thread every `HOST_SAMPLE_SECONDS` after that, each stamped
    with ``time.monotonic()``. A node that does not answer leaves both empty,
    and the benchmark is none the worse.
    """

    def __init__(self, address: str, interval: float = HOST_SAMPLE_SECONDS) -> None:
        self.address = address
        self.interval = interval
        self.started = time.monotonic()
        self.ended = self.started
        self.before: dict[str, float | None] | None = None
        self.samples: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="benchmark-host-sampler", daemon=True
        )

    def _read(self) -> dict[str, float | None] | None:
        try:
            return _read_host(self.address)
        except Exception as exc:  # noqa: BLE001 — a reading is never a failure
            logger.debug("host reading of %s skipped: %s", self.address or "local", exc)
            return None

    def _run(self) -> None:
        while True:
            reading = self._read()
            if reading and not self._stop.is_set():
                self.samples.append({"t": time.monotonic(), **reading})
            if self._stop.wait(self.interval):
                return

    def __enter__(self) -> "_HostSampler":
        self.before = self._read()
        self.started = time.monotonic()
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.ended = time.monotonic()
        self._stop.set()
        self._thread.join(timeout=30)


def _host_figures(host: _HostSampler, results: dict, kind: str) -> dict[str, Any]:
    """What the node did while the driver ran, for the results.

    Every figure is ``None`` when it was not read — an unanswering node, a
    benchmark over before the first reading, a GPU that reports no memory —
    and never zero. How busy the GPU was, what it drew and the energy that
    follows are ``None`` under `MIN_HOST_SAMPLES` readings. Energy is the GPU's alone (``power_draw``), not the
    node's: mean power over each measured request times how long it took,
    averaged over the requests; a request no reading fell inside takes the
    mean of the whole run. A chat benchmark has no requests of ours to
    bracket, so its item is the run.

    Each test's ``at`` is rewritten from the driver's clock to seconds since
    the benchmark began.
    """
    samples = host.samples

    def series(key: str) -> list[float]:
        return [s[key] for s in samples if s.get(key) is not None]

    def mean(values: list[float]) -> float | None:
        return sum(values) / len(values) if values else None

    def gb(mib: float | None) -> float | None:
        return round(mib / 1024, 2) if mib is not None else None

    memory = series("memory_mib")
    peak = max(memory) if memory else None
    base = (host.before or {}).get("memory_mib")
    enough = len(samples) >= MIN_HOST_SAMPLES
    busy = series("gpu_utilization") if enough else []
    power = mean(series("gpu_power_w")) if enough else None
    gpu_memory = series("gpu_memory_mib")

    tests = [t for t in results.get("tests") or [] if isinstance(t.get("at"), float)]
    energy: float | None = None
    if power is not None:
        if tests:
            spent = []
            for test in tests:
                end = test["at"] + test["seconds"]
                inside = [
                    s["gpu_power_w"]
                    for s in samples
                    if test["at"] <= s["t"] <= end and s.get("gpu_power_w") is not None
                ]
                spent.append((mean(inside) or power) * test["seconds"] / 3600)
            energy = mean(spent)
        elif kind not in ENERGY_ITEM:
            energy = power * (host.ended - host.started) / 3600
    for test in tests:
        test["at"] = round(test["at"] - host.started, 2)

    return {
        "node_memory_peak_gb": gb(peak),
        "node_memory_rise_gb": (
            gb(peak - base) if peak is not None and base is not None else None
        ),
        "gpu_memory_peak_gb": gb(max(gpu_memory)) if gpu_memory else None,
        "gpu_utilization_mean": round(mean(busy), 1) if busy else None,
        "gpu_utilization_peak": round(max(busy), 1) if busy else None,
        "gpu_power_mean_w": round(power, 1) if power is not None else None,
        "gpu_energy_wh_per_item": (
            float(f"{energy:.3g}") if energy is not None else None
        ),
        "gpu_energy_item": ENERGY_ITEM.get(kind, "run"),
        "host_samples": len(samples),
    }


def _ready_seconds(deployment: dict) -> float | None:
    """How long the run took from its start to answering, off its own record."""
    began = deployment.get("started_at") or deployment.get("created_at")
    ready = deployment.get("ready_at")
    try:
        took = (
            datetime.fromisoformat(str(ready)) - datetime.fromisoformat(str(began))
        ).total_seconds()
    except (TypeError, ValueError):
        return None
    return round(took, 1) if took >= 0 else None


#: What a benchmark asks of the engine when the request names nothing. Modest
#: on purpose — a run should finish in a couple of minutes on one GB10, and an
#: operator who wants the long tail passes ``pp``/``tg``/``concurrency``.
BENCHY_DEFAULTS: dict[str, Any] = {
    "pp": [512, 2048],
    "tg": [128],
    "runs": 3,
    "concurrency": [1, 4],
    "depth": [0],
    "timeout": 1800,
}


def _tokenizer_repo(model: str) -> str:
    """The repository to load the tokenizer from when the model's own has none.

    A GGUF repository often carries the weights alone, since the engine reads
    the tokenizer inside the file. llama-benchy then builds an empty one from
    ``config.json`` and dies dividing by zero, so it is pointed at the model
    the repository says it was made from. Empty when the model's own will do,
    or when the hub does not say.
    """
    if "/" not in model:
        return ""
    try:
        from huggingface_hub import HfApi  # noqa: PLC0415

        from spark_pulse.config import config  # noqa: PLC0415

        info = HfApi(token=config.hf_token or None).model_info(model, timeout=10)
        names = {
            str(getattr(f, "rfilename", "")).lower()
            for f in getattr(info, "siblings", None) or []
        }
        if not any(n.endswith(".gguf") for n in names) or names & {
            "tokenizer.json",
            "tokenizer_config.json",
        }:
            return ""
        base = getattr(getattr(info, "card_data", None), "base_model", None)
        if isinstance(base, (list, tuple)):
            base = base[0] if base else ""
        return str(base or "").strip()
    except Exception as exc:  # noqa: BLE001 — without it the tool decides alone
        logger.info("No tokenizer repository for %s: %s", model, exc)
        return ""


#: Engines that answer 400 to a streaming request carrying ``return_token_ids``.
#: llama-benchy 0.4.0 (the latest) sets it on every request, to read the token
#: ids off each chunk. These are told it is false: ``--extra-body`` is merged
#: into the payload after that field is set, so it wins (client.py's
#: ``_build_generation_payload``), and the value is parsed as JSON, so ``false``
#: is the boolean the engine wants and ``False`` would be a string. The tool then
#: counts a reply's tokens from the stream's own ``usage`` and spreads them over
#: the chunk times, which gives the same speed to within a chunk; only the peak
#: speed, which reads single tokens, is less exact.
NO_TOKEN_IDS_ENGINES = ("sglang",)

#: How often a running benchmark's progress file is read.
PROGRESS_SECONDS = 2.0


def _refuses_token_ids(engine: str | None) -> bool:
    return any(str(engine or "").startswith(name) for name in NO_TOKEN_IDS_ENGINES)


def _benchy_command(
    base_url: str,
    out_path: str,
    params: dict,
    *,
    progress_path: str = "",
    engine: str = "",
) -> list[str]:
    """The ``llama-benchy`` invocation for one run.

    Invoked as ``python -m llama_benchy`` with this process's interpreter, not
    as the ``llama-benchy`` console script: the script lands in ``~/.local/bin``
    for a user install, which the systemd unit's PATH never has, whereas the
    module is importable wherever ``spark-pulse[benchmarking]`` was installed.
    """

    def _list(key: str) -> list[str]:
        value = params.get(key, BENCHY_DEFAULTS[key])
        if not isinstance(value, (list, tuple)):
            value = [value]
        return [str(int(v)) for v in value]

    cmd = [
        sys.executable,
        "-m",
        "llama_benchy",
        "--base-url",
        base_url,
        "--format",
        "json",
        "--save-result",
        out_path,
        # The coherence probe asks the model to reproduce a passage and grades
        # it; a performance run does not need a grade, and a reasoning model
        # can fail it on style alone.
        "--skip-coherence",
        "--runs",
        str(int(params.get("runs", BENCHY_DEFAULTS["runs"]))),
        "--pp",
        *_list("pp"),
        "--tg",
        *_list("tg"),
        "--depth",
        *_list("depth"),
        "--concurrency",
        *_list("concurrency"),
    ]
    model = str(params.get("model") or "").strip()
    if model and model != "unknown":
        cmd += ["--model", model]
        # The repository id loads the tokenizer; the server answers to the name
        # the run was started under (`--served-model-name`), and vLLM refuses
        # any other with a 404.
        served = str(params.get("served_model") or "").strip()
        if served and served != model:
            cmd += ["--served-model-name", served]
        tokenizer = str(params.get("tokenizer") or "").strip()
        if tokenizer:
            cmd += ["--tokenizer", tokenizer]
    if progress_path:
        cmd += ["--emit-progress", progress_path]
    if _refuses_token_ids(engine):
        cmd += ["--extra-body", "return_token_ids=false"]
    return cmd


def _planned_requests(params: dict) -> int:
    """How many measured requests a run of ``params`` sends: its progress total.

    One batch of ``concurrency`` requests per run for each combination of
    depth, prompt size and reply size; the warm-up run is not counted, since
    the tool does not report it.
    """

    def _levels(key: str) -> list[int]:
        value = params.get(key, BENCHY_DEFAULTS[key])
        return [
            int(v) for v in (value if isinstance(value, (list, tuple)) else [value])
        ]

    runs = int(params.get("runs", BENCHY_DEFAULTS["runs"]))
    grid = len(_levels("depth")) * len(_levels("pp")) * len(_levels("tg"))
    return grid * sum(_levels("concurrency")) * runs


def _progress_events(path: str) -> list[dict]:
    """The events llama-benchy has written so far; a half-written line is skipped."""
    events: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
    except OSError:
        pass
    return events


def _set_progress(benchmark_id: str, done: int, total: int) -> None:
    """Say, on the record, how many of its requests have been answered."""
    with _transaction():
        record = _get_row(benchmark_id)
        if record is None or record.get("status") not in ACTIVE_STATUSES:
            return
        if record.get("progress") == {"done": done, "total": total}:
            return
        record["progress"] = {"done": done, "total": total}
        _upsert_row(record)
        _cache_put(record)


class _ProgressWatcher:
    """Reads llama-benchy's progress file while it runs and keeps the record current."""

    def __init__(self, benchmark_id: str, path: str, total: int) -> None:
        self._id, self._path, self._total = benchmark_id, path, total
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"benchmark-progress-{benchmark_id[:8]}", daemon=True
        )

    def _run(self) -> None:
        while not self._stop.wait(PROGRESS_SECONDS):
            try:
                done = sum(
                    1
                    for e in _progress_events(self._path)
                    if e.get("type") == "request_end"
                )
                _set_progress(self._id, done, self._total)
            except Exception as exc:  # noqa: BLE001 — a missed reading is not a failure
                logger.debug("benchmark %s progress failed: %s", self._id, exc)

    def __enter__(self) -> "_ProgressWatcher":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


_TOKEN_COUNTING = (
    ("assuming 1 token per chunk", "chunks"),
    ("using local tokenization", "tokenizer"),
    ("using stream usage token count", "usage"),
)


def _token_counting(stdout: str) -> str:
    """How the tool counted a reply's tokens, from the warning it printed once."""
    for phrase, how in _TOKEN_COUNTING:
        if phrase in stdout:
            return how
    return "token_ids"


def _failure_reason(stdout: str, events: list[dict]) -> str:
    """Why no request returned a reading, in the engine's own words.

    The first request the tool reported as ended with an error; failing that
    the first line it printed that names a refused or failed request.
    """
    for event in events:
        if event.get("type") == "request_end" and event.get("error"):
            return str(event["error"]).strip()[:500]
    for line in stdout.splitlines():
        if line.startswith(("HTTP ", "Error during run", "Warmup failed")):
            return line.strip()[:500]
    return "no request returned a reading"


def _mean(entry: dict, key: str) -> float | None:
    stat = entry.get(key)
    if isinstance(stat, dict) and isinstance(stat.get("mean"), (int, float)):
        return float(stat["mean"])
    if isinstance(stat, (int, float)):
        return float(stat)
    return None


def _summarize_benchy(raw: dict) -> dict:
    """Flatten a llama-benchy report into what is stored: the per-test table.

    No headline is stored. The report measured a grid (users x prompt sizes),
    and a mean over it is a number that belongs to no situation, so the figures
    a reader sees are read off the table at a stated condition, every time it
    is read (`benchmark_figures.headline`). The per-test table is kept under
    ``tests`` and the whole report under ``raw`` minus its time series, which
    are large and only meaningful in the tool's own plots.
    """
    tests = []
    for entry in raw.get("benchmarks") or []:
        if not isinstance(entry, dict):
            continue
        tests.append(
            {
                "concurrency": entry.get("concurrency"),
                "prompt_size": entry.get("prompt_size"),
                "response_size": entry.get("response_size"),
                "context_size": entry.get("context_size"),
                "prefill_phase": bool(entry.get("is_context_prefill_phase")),
                "pp_tps": _mean(entry, "pp_throughput"),
                "tg_tps": _mean(entry, "tg_throughput"),
                "peak_tps": _mean(entry, "peak_throughput"),
                "ttft_ms": _mean(entry, "e2e_ttft"),
            }
        )
    return {
        "tool": "llama-benchy",
        "tool_version": raw.get("version"),
        "model": raw.get("model"),
        "tests": tests,
        "raw": {
            **{k: v for k, v in raw.items() if k != "benchmarks"},
            "benchmarks": [
                {k: v for k, v in e.items() if not str(k).endswith("_over_time")}
                for e in (raw.get("benchmarks") or [])
                if isinstance(e, dict)
            ],
        },
    }


# ── Pictures and clips ───────────────────────────────────────────────────────

#: The kinds timed as pictures or clips. Which kinds can be benchmarked at all
#: is `DRIVERS`, below every driver.
MEDIA_KINDS = frozenset({"image", "video"})

#: What a media benchmark asks for when the request names nothing.
#:
#: Pictures: three at 1024x1024 after one that is thrown away, because the
#: first request after a start pays for whatever the engine loads lazily.
#: Clips: one, short, and no warm-up — a clip takes minutes on a GB10 (three
#: seconds of Wan 2.2 TI2V-5B took five to seven), so a second one doubles the
#: wait to learn little. ``steps`` is left to the server unless asked for: the
#: right count is the model's, and a recipe's notes say what it is.
MEDIA_DEFAULTS: dict[str, dict[str, Any]] = {
    "image": {
        "requests": 3,
        "warmup": True,
        "size": "1024x1024",
        "timeout": 900,
        "prompt": "A lighthouse on a cliff at dawn, waves below, photograph",
    },
    "video": {
        "requests": 1,
        "warmup": False,
        "seconds": 3,
        "timeout": 3600,
        "prompt": "A red fox runs through a snowy park toward the camera",
    },
}

#: How often a clip's job is asked whether it is done. A clip's time is read
#: to this precision, which is nothing beside the minutes it takes.
VIDEO_POLL_SECONDS = 2.0

#: A job in one of these is still being made; anything else has ended.
_VIDEO_PENDING = frozenset({"queued", "in_progress"})


def benchmark_kind(serves: str | None) -> str | None:
    """The kind a run that serves ``serves`` is benchmarked as, or ``None``.

    A kind is measured when `DRIVERS` has a row for it. Asked by the router
    before a record is made, so a kind with no driver is refused at the click
    rather than failing in the background.
    """
    kind = serves or "chat"
    return kind if kind in DRIVERS else None


def no_driver_reason(serves: str | None) -> str:
    """Why a run that serves ``serves`` cannot be benchmarked, for whoever asked.

    Names the kind and the kinds that can be measured, read off `DRIVERS`, so
    the sentence is right the day a driver is added.
    """
    return (
        f"no benchmark driver exists for {serves or 'chat'} yet; "
        f"a benchmark can measure: {', '.join(sorted(DRIVERS))}"
    )


def _kind_of(record: dict) -> str:
    """What the run a benchmark names serves, read where the run is recorded.

    The benchmark record does not carry it: the deployment does, and kept it
    from its recipe when it started. A run that cannot be found is chat, as it
    was before there was anything else to be.
    """
    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    try:
        deployment = tools.deploy_dispatch.get_deployment(
            record.get("deployment_id", "")
        )
    except Exception:  # noqa: BLE001 — unknown is chat, never a failed benchmark
        return "chat"
    return str((deployment or {}).get("serves") or "chat")


def _media_settings(kind: str, params: dict) -> dict[str, Any]:
    """What one request asks for: the caller's values over the kind's defaults."""
    defaults = MEDIA_DEFAULTS[kind]
    settings: dict[str, Any] = {
        "prompt": str(params.get("prompt") or defaults["prompt"]),
    }
    size = params.get("size") or defaults.get("size")
    if size:
        settings["size"] = str(size)
    if params.get("steps") is not None:
        settings["steps"] = int(params["steps"])
    if params.get("guidance_scale") is not None:
        settings["guidance_scale"] = float(params["guidance_scale"])
    if kind == "video":
        # Frames and a frame rate say a length too, and say it the same way on
        # both engines; `seconds` means 24 frames each on vLLM-Omni whatever
        # the model was made for. When frames are named, seconds are not sent.
        if params.get("num_frames") is not None:
            settings["num_frames"] = int(params["num_frames"])
            if params.get("fps") is not None:
                settings["fps"] = int(params["fps"])
        else:
            settings["seconds"] = int(params.get("seconds") or defaults["seconds"])
    return settings


def _served_name(client: Any, base_url: str, deployment: dict) -> str:
    """The name the server answers to: the record's, else what it lists."""
    served = str(deployment.get("served_model") or "").strip()
    if served:
        return served
    try:
        listed = client.get(f"{base_url}/models", timeout=20).json()
        return str(listed["data"][0]["id"])
    except Exception:  # noqa: BLE001 — a server with no listing still takes a name
        return str(deployment.get("model") or "")


def _refusal(response: Any) -> str:
    return f"{response.status_code} {str(response.text)[:400]}"


def _one_picture(
    client: Any, base_url: str, model: str, s: dict, timeout: float
) -> dict:
    """Ask for one picture; the size of the answer in bytes. Raises on a refusal."""
    body: dict[str, Any] = {
        "model": model,
        "prompt": s["prompt"],
        "n": 1,
        "response_format": "b64_json",
    }
    if "size" in s:
        body["size"] = s["size"]
    if "steps" in s:
        body["num_inference_steps"] = s["steps"]
    if "guidance_scale" in s:
        body["guidance_scale"] = s["guidance_scale"]
    response = client.post(f"{base_url}/images/generations", json=body, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"the engine refused the picture: {_refusal(response)}")
    return {"bytes": len(response.content)}


def _one_clip(client: Any, base_url: str, model: str, s: dict, timeout: float) -> dict:
    """Make one clip — create the job, wait for it, fetch it; its size in bytes.

    With the size in bytes, under ``clip``, whatever of ``size``, ``seconds``,
    ``fps`` and ``num_frames`` the clip file and the finished job say: a
    request that names only seconds leaves the frame size and rate to the
    server, and only what it made knows what it chose. See `_clip_facts`.

    A multipart form, which is what both engines read. The job is polled until
    it leaves ``queued``/``in_progress``; anything but ``completed`` is a
    failure with the engine's own words.
    """
    form: dict[str, str] = {"model": model, "prompt": s["prompt"]}
    for field, key in (
        ("size", "size"),
        ("seconds", "seconds"),
        ("num_frames", "num_frames"),
        ("fps", "fps"),
        ("num_inference_steps", "steps"),
        ("guidance_scale", "guidance_scale"),
    ):
        if key in s:
            form[field] = str(s[key])
    deadline = time.monotonic() + timeout
    # `files` with no file name is how httpx sends plain multipart fields.
    response = client.post(
        f"{base_url}/videos",
        files={name: (None, value) for name, value in form.items()},
        timeout=60,
    )
    if response.status_code != 200:
        raise RuntimeError(f"the engine refused the clip: {_refusal(response)}")
    job = str(response.json().get("id") or "")
    if not job:
        raise RuntimeError("the engine accepted the clip but named no job")
    while True:
        state = client.get(f"{base_url}/videos/{job}", timeout=30).json()
        status = str(state.get("status") or "")
        if status not in _VIDEO_PENDING:
            break
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"the clip was still {status} after {timeout:.0f}s (job {job})"
            )
        time.sleep(VIDEO_POLL_SECONDS)
    if status != "completed":
        reason = state.get("error") or "no reason given"
        raise RuntimeError(f"the clip ended as {status}: {str(reason)[:400]}")
    content = client.get(f"{base_url}/videos/{job}/content", timeout=300)
    if content.status_code != 200:
        raise RuntimeError(f"the clip could not be fetched: {_refusal(content)}")
    made: dict[str, Any] = {"bytes": len(content.content)}
    said: dict[str, Any] = {
        k: _number(state.get(k)) for k in ("seconds", "fps", "num_frames")
    }
    if isinstance(state.get("size"), str):
        said["size"] = state["size"]
    # The file over the job: the job repeats what was asked, the file is what
    # was made (three seconds asked of LTX-2.5 came back as 65 frames, 2.7 s).
    said.update(_clip_facts(content.content))
    said = {k: v for k, v in said.items() if v}
    if said:
        made["clip"] = said
    return made


_MP4_PARENTS = frozenset({b"moov", b"trak", b"mdia", b"minf", b"stbl"})


def _mp4_boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """The boxes between ``start`` and ``end``: each one's type and body span."""
    while start + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, start)
        head = 8
        if size == 1:
            (size,) = struct.unpack_from(">Q", data, start + 8)
            head = 16
        elif size == 0:
            size = end - start
        if size < head or start + size > end:
            return
        yield kind, start + head, start + size
        start += size


def _clip_facts(data: bytes) -> dict[str, Any]:
    """What an MP4 says of its video track: ``size``, frames, seconds, fps.

    Read off the file the engine returned, because a request that names only
    seconds leaves the frame size and rate to the server and neither engine's
    job says what it chose (LTX-2.5 on SGLang named no frames at all). The
    track header gives the frame size, the media header its length, and the
    sample table the count of frames. Whatever is not an MP4, or is one this
    does not follow, is ``{}``: nothing is guessed.
    """
    found: dict[str, Any] = {}

    def walk(start: int, end: int, track: dict[str, Any] | None) -> None:
        for kind, a, b in _mp4_boxes(data, start, end):
            if kind == b"trak":
                inner: dict[str, Any] = {}
                walk(a, b, inner)
                if inner.get("handler") == b"vide":
                    found.update(inner)
            elif kind in _MP4_PARENTS:
                walk(a, b, track)
            elif track is None:
                continue
            elif kind == b"tkhd":
                width, height = struct.unpack_from(">II", data, b - 8)
                track["size"] = f"{width >> 16}x{height >> 16}"
            elif kind == b"hdlr":
                track["handler"] = data[a + 8 : a + 12]
            elif kind == b"mdhd":
                fmt, at = (">IQ", a + 20) if data[a] == 1 else (">II", a + 12)
                scale, ticks = struct.unpack_from(fmt, data, at)
                if scale:
                    track["seconds"] = ticks / scale
            elif kind == b"stts":
                (entries,) = struct.unpack_from(">I", data, a + 4)
                track["num_frames"] = sum(
                    struct.unpack_from(">I", data, a + 8 + 8 * n)[0]
                    for n in range(entries)
                )

    try:
        walk(0, len(data), None)
    except (struct.error, IndexError):
        return {}
    found.pop("handler", None)
    if found.get("seconds") and found.get("num_frames"):
        found["fps"] = round(found["num_frames"] / found["seconds"], 3)
    return found


def _number(value: Any) -> float | None:
    """``value`` as a number when it is one, or a string that spells one."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _media_speeds(kind: str, settings: dict, tests: list[dict], mean: float) -> dict:
    """Speeds that follow from what was asked for and how long it took.

    Nothing here is assumed: megapixels need a ``WxH`` size, seconds a step
    need the step count to have been sent, and a clip's frames are the frames
    made — read off the clip file or named by its finished job — or, where
    neither says, the frames asked for, or seconds times a frame rate the
    request named. ``clip_size`` is the frame size the same way. What cannot
    be worked out is ``None``.
    """
    speeds: dict[str, float | None] = {
        "seconds_per_step": (
            round(mean / settings["steps"], 3) if settings.get("steps") else None
        )
    }
    if kind == "image":
        width, _, height = str(settings.get("size") or "").lower().partition("x")
        pixels = (_number(width) or 0) * (_number(height) or 0)
        speeds["megapixels_per_second"] = (
            round(pixels / 1e6 / mean, 3) if pixels and mean else None
        )
        return speeds
    said = next((t["clip"] for t in tests if t.get("clip")), {})
    # What was made over what was asked, where the clip or its job said.
    fps = said.get("fps") or settings.get("fps")
    frames = said.get("num_frames") or settings.get("num_frames")
    length = said.get("seconds") or settings.get("seconds")
    if not frames and length and fps:
        frames = length * fps
    if not length and frames and fps:
        length = frames / fps
    speeds["clip_size"] = said.get("size") or settings.get("size") or None
    speeds["clip_seconds"] = round(length, 2) if length else None
    speeds["clip_frames"] = int(frames) if frames else None
    speeds["compute_seconds_per_clip_second"] = (
        round(mean / length, 2) if length and mean else None
    )
    speeds["frames_per_second"] = round(frames / mean, 3) if frames and mean else None
    return speeds


def _summarize_media(
    kind: str, model: str, settings: dict, tests: list[dict], warmup: float | None
) -> dict:
    """The figures the page and compare read for a picture or clip benchmark.

    Seconds for one, not tokens a second: ``throughput`` and ``ttft_ms`` are
    left out rather than filled with something that is not tokens, so a column
    that reads them shows a dash and a comparison never sets a picture's
    seconds beside a model's tokens.
    """
    seconds = [t["seconds"] for t in tests]
    mean = sum(seconds) / len(seconds)
    return {
        "tool": "spark-pulse",
        "kind": kind,
        "model": model,
        "seconds_per_item": round(mean, 2),
        "seconds_min": round(min(seconds), 2),
        "seconds_max": round(max(seconds), 2),
        "items_per_minute": round(60.0 / mean, 2) if mean else None,
        "items": len(seconds),
        "warmup_seconds": round(warmup, 2) if warmup is not None else None,
        **_media_speeds(kind, settings, tests, mean),
        "settings": {k: v for k, v in settings.items() if k != "prompt"},
        "prompt": settings["prompt"],
        "tests": tests,
    }


def _run_media(record: dict, params: dict, *, kind: str) -> dict:
    """Time pictures or clips on the deployment the record names.

    A client of the run's own HTTP endpoint, as the chat benchmark is: on the
    node rank zero runs on, by the name the server answers to. One request
    after another — both engines serve one at a time, so several at once would
    measure the queue.
    """
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    deployment = tools.deploy_dispatch.get_deployment(record.get("deployment_id", ""))
    deployment = deployment or {}
    port = int(params.get("port") or deployment.get("port") or 8000)
    base_url = f"http://{tools.readiness.api_host_of(deployment)}:{port}/v1"
    defaults = MEDIA_DEFAULTS[kind]
    settings = _media_settings(kind, params)
    count = max(1, min(int(params.get("requests") or defaults["requests"]), 20))
    warm = bool(params.get("warmup", defaults["warmup"]))
    timeout = float(params.get("timeout") or defaults["timeout"])
    one = _one_picture if kind == "image" else _one_clip

    def timed(client: Any, model: str) -> dict:
        started = time.monotonic()
        made = one(client, base_url, model, settings, timeout)
        return {"seconds": round(time.monotonic() - started, 2), "at": started, **made}

    try:
        with httpx.Client() as client:
            model = _served_name(client, base_url, deployment)
            logger.info(
                "Running %s benchmark: %d request(s) to %s as %s, %s",
                kind,
                count,
                base_url,
                model,
                {k: v for k, v in settings.items() if k != "prompt"},
            )
            warmup = timed(client, model)["seconds"] if warm else None
            tests = [timed(client, model) for _ in range(count)]
    except httpx.HTTPError as exc:
        raise RuntimeError(f"the engine at {base_url} did not answer: {exc}") from exc
    return _summarize_media(kind, model, settings, tests, warmup)


# ── Embeddings ───────────────────────────────────────────────────────────────

#: What an embedding benchmark asks for when the request names nothing: at
#: least twenty requests of sixteen texts of about 128 words each, after one
#: that is thrown away, and for at least ``min_seconds``. Twenty requests alone
#: were over in a second on a small model (bge-m3 on a GB10), before the node
#: had been read twice; ten seconds is ten readings and still not a wait.
EMBEDDING_DEFAULTS: dict[str, Any] = {
    "requests": 20,
    "min_seconds": 10,
    "batch_size": 16,
    "words": 128,
    "warmup": True,
    "timeout": 120,
}

#: The most requests one embedding benchmark sends, asked for or not.
EMBEDDING_MAX_REQUESTS = 1000

_EMBEDDING_WORDS = (
    "the cluster serves a model from memory that the processor and the "
    "accelerator share so a run is planned by what the whole node can hold"
).split()


def _embedding_texts(request: int, batch_size: int, words: int) -> list[str]:
    """``batch_size`` texts of ``words`` words, no two alike across a benchmark.

    Each starts with its own number, so a server that caches by input answers
    none of them from the cache.
    """
    texts = []
    for i in range(batch_size):
        start = request * batch_size + i
        body = [
            _EMBEDDING_WORDS[(start + n) % len(_EMBEDDING_WORDS)]
            for n in range(max(0, words - 1))
        ]
        texts.append(" ".join([f"text{start}", *body]))
    return texts


def _one_embedding(
    client: Any, base_url: str, model: str, texts: list[str], timeout: float
) -> dict:
    """Embed one batch: the tokens the server counted (or None) and the width."""
    response = client.post(
        f"{base_url}/embeddings",
        json={"model": model, "input": texts},
        timeout=timeout,
    )
    if response.status_code != 200:
        raise RuntimeError(f"the engine refused the texts: {_refusal(response)}")
    answer = response.json()
    data = answer.get("data") or []
    if len(data) != len(texts):
        raise RuntimeError(
            f"the engine answered {len(data)} embeddings for {len(texts)} texts"
        )
    usage = answer.get("usage") or {}
    tokens = usage.get("prompt_tokens") or usage.get("total_tokens")
    return {
        "tokens": int(tokens) if isinstance(tokens, (int, float)) and tokens else None,
        "dimensions": len(data[0].get("embedding") or []),
    }


def _summarize_embedding(
    model: str, settings: dict, tests: list[dict], warmup: float | None, dimensions: int
) -> dict:
    """The figures the page and compare read for an embedding benchmark.

    Requests, texts and tokens a second over the time the requests took, one
    after another. ``tokens_per_second`` is ``None`` when the server's answers
    carried no usage: it is not guessed from the words. ``throughput`` is left
    out, as for pictures: it means generated tokens everywhere else.
    """
    seconds = [t["seconds"] for t in tests]
    total = sum(seconds)
    texts = len(tests) * settings["batch_size"]
    counted = [t["tokens"] for t in tests]
    tokens = sum(counted) if all(c is not None for c in counted) else None
    return {
        "tool": "spark-pulse",
        "kind": "embedding",
        "model": model,
        "requests_per_second": round(len(tests) / total, 2) if total else None,
        "texts_per_second": round(texts / total, 2) if total else None,
        "tokens_per_second": round(tokens / total, 1) if tokens and total else None,
        "seconds_per_request": round(total / len(tests), 3),
        "seconds_min": round(min(seconds), 3),
        "seconds_max": round(max(seconds), 3),
        "requests": len(tests),
        "texts": texts,
        "tokens": tokens,
        "dimensions": dimensions,
        "warmup_seconds": round(warmup, 3) if warmup is not None else None,
        "settings": settings,
        "tests": tests,
    }


def _run_embedding(record: dict, params: dict) -> dict:
    """Time batches of texts through ``/v1/embeddings`` on the record's run.

    One request after another, as the media driver does: what is measured is
    the server's time for a batch, and the batch is where an embedding server
    is parallel. The first request is a warm-up and is not counted. At least
    ``requests`` are sent, and more until ``min_seconds`` have passed.
    """
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    deployment = tools.deploy_dispatch.get_deployment(record.get("deployment_id", ""))
    deployment = deployment or {}
    port = int(params.get("port") or deployment.get("port") or 8000)
    base_url = f"http://{tools.readiness.api_host_of(deployment)}:{port}/v1"
    d = EMBEDDING_DEFAULTS

    def whole(key: str, most: int) -> int:
        return max(1, min(int(params.get(key) or d[key]), most))

    count = whole("requests", EMBEDDING_MAX_REQUESTS)
    at_least = max(
        0.0, min(float(params.get("min_seconds", d["min_seconds"]) or 0), 600.0)
    )
    settings = {"batch_size": whole("batch_size", 1024), "words": whole("words", 8192)}
    warm = bool(params.get("warmup", d["warmup"]))
    timeout = float(params.get("timeout") or d["timeout"])

    def timed(client: Any, model: str, request: int) -> dict:
        texts = _embedding_texts(request, settings["batch_size"], settings["words"])
        started = time.monotonic()
        answer = _one_embedding(client, base_url, model, texts, timeout)
        return {
            "seconds": round(time.monotonic() - started, 3),
            "at": started,
            **answer,
        }

    try:
        with httpx.Client() as client:
            model = _served_name(client, base_url, deployment)
            logger.info(
                "Running embedding benchmark: %d request(s) to %s as %s, %s",
                count,
                base_url,
                model,
                settings,
            )
            # Request numbers start after the warm-up's, so no text repeats.
            warmup = timed(client, model, 0)["seconds"] if warm else None
            began = time.monotonic()
            tests: list[dict] = []
            # The requests asked for, then more until `min_seconds` have
            # passed — never past the cap, so a server that answers in no
            # time at all still ends.
            while len(tests) < count or (
                time.monotonic() - began < at_least
                and len(tests) < EMBEDDING_MAX_REQUESTS
            ):
                tests.append(timed(client, model, len(tests) + 1))
    except httpx.HTTPError as exc:
        raise RuntimeError(f"the engine at {base_url} did not answer: {exc}") from exc
    dimensions = tests[0].pop("dimensions")
    for test in tests[1:]:
        test.pop("dimensions")
    return _summarize_embedding(model, settings, tests, warmup, dimensions)


# ── Speech and transcription ─────────────────────────────────────────────────

#: What a speech benchmark asks for when the request names nothing: eight
#: phrases, after one that is thrown away, as WAV, and one more request in the
#: streaming form to time the first sound. No voice and no language are sent
#: unless asked for: a server that needs a voice is given the first it lists.
SPEECH_DEFAULTS: dict[str, Any] = {
    "requests": 8,
    "warmup": True,
    "stream": True,
    "response_format": "wav",
    "timeout": 300,
}

#: The phrases a speech benchmark speaks when the request names no text, one
#: after the other: English and Russian, the two languages every voice model
#: tried on a GB10 claims, of about the length of a sentence an assistant says.
SPEECH_TEXTS = (
    "The cluster is ready, and the model you asked for will answer in a moment.",
    "Кластер готов, и модель, которую вы выбрали, ответит через минуту.",
)

#: What a transcription benchmark asks for when the request names nothing: ten
#: transcriptions of the packaged English recording, after one thrown away.
#: ``api: auto`` tries ``/v1/audio/transcriptions`` and falls back to a chat
#: completion carrying the audio, which is how a recogniser served as a chat
#: model (Nemotron 3.5 Transcribe) answers.
TRANSCRIPTION_DEFAULTS: dict[str, Any] = {
    "requests": 10,
    "min_seconds": 10,
    "warmup": True,
    "language": "en",
    "api": "auto",
    "timeout": 300,
}

TRANSCRIPTION_APIS = ("auto", "transcriptions", "chat")

#: The most requests one transcription benchmark sends, asked for or not. Ten
#: clips of eleven seconds were over in 1.4 s on Whisper turbo (a GB10), before
#: the node had been read three times; ``min_seconds`` keeps it going, this
#: ends it.
TRANSCRIPTION_MAX_REQUESTS = 1000

#: The recordings a transcription benchmark sends, with what is said in them:
#: two FLEURS test clips (CC BY 4.0), attributed in the file beside them.
BENCH_AUDIO_DIR = Path(__file__).resolve().parent.parent / "data" / "bench-audio"

#: Answers that say "not this way" rather than "not this audio": on these the
#: ``auto`` API tries the chat completion.
_NOT_THIS_API = frozenset({400, 404, 405})

#: The English name of a language, which a chat-served recogniser is told.
_LANGUAGE_NAMES = {"en": "English", "ru": "Russian"}


def bench_audio() -> dict[str, dict[str, str]]:
    """The packaged recordings by language: ``{"en": {"path", "text"}, ...}``."""
    refs = json.loads((BENCH_AUDIO_DIR / "references.json").read_text("utf-8"))
    return {
        lang: {"path": str(BENCH_AUDIO_DIR / clip["file"]), "text": clip["text"]}
        for lang, clip in refs["clips"].items()
    }


def _wav_facts(data: bytes) -> dict[str, Any]:
    """Length and sample rate of a RIFF WAV answer; ``{}`` when it is not one.

    Read off the chunks rather than with :mod:`wave`, which refuses the
    32-bit float WAV some servers write. A streamed WAV may say 0 or 0xFFFFFFFF
    for its data size; the bytes that came are counted instead.
    """
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return {}
    pos, rate, byte_rate = 12, None, None
    while pos + 8 <= len(data):
        cid, size = data[pos : pos + 4], int.from_bytes(
            data[pos + 4 : pos + 8], "little"
        )
        body = pos + 8
        if cid == b"fmt " and size >= 16:
            rate = int.from_bytes(data[body + 4 : body + 8], "little")
            byte_rate = int.from_bytes(data[body + 8 : body + 12], "little")
        elif cid == b"data":
            available = len(data) - body
            if size in (0, 0xFFFFFFFF) or size > available:
                size = available
            if not byte_rate:
                return {}
            return {"seconds": size / byte_rate, "sample_rate": rate}
        pos = body + size + (size & 1)
    return {}


def _normalized_words(text: str) -> list[str]:
    """Lower case, punctuation and symbols as spaces: the words compared."""
    import unicodedata  # noqa: PLC0415

    text = unicodedata.normalize("NFKC", text).lower()
    text = "".join(" " if unicodedata.category(c)[0] in "PSZ" else c for c in text)
    return text.split()


def word_error_rate(reference: str, heard: str) -> float:
    """Word edits from ``reference`` to ``heard`` over the reference's words."""
    ref, hyp = _normalized_words(reference), _normalized_words(heard)
    prev = list(range(len(hyp) + 1))
    for i, word in enumerate(ref, 1):
        cur = [i]
        for j, other in enumerate(hyp, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (word != other)))
        prev = cur
    return prev[-1] / max(len(ref), 1)


def _audio_service(record: dict, params: dict) -> tuple[dict, str]:
    """The run a benchmark names and the base URL of its API."""
    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    deployment = tools.deploy_dispatch.get_deployment(record.get("deployment_id", ""))
    deployment = deployment or {}
    port = int(params.get("port") or deployment.get("port") or 8000)
    return deployment, f"http://{tools.readiness.api_host_of(deployment)}:{port}/v1"


def _first_voice(client: Any, base_url: str) -> str | None:
    """The first voice the server lists, for a server that needs one named."""
    try:
        listed = client.get(f"{base_url}/audio/voices", timeout=20).json()
    except Exception:  # noqa: BLE001 — a server with no listing takes none
        return None
    if isinstance(listed, dict):
        listed = listed.get("voices") or listed.get("data") or []
    for voice in listed if isinstance(listed, list) else []:
        name = (
            voice.get("id") or voice.get("name") if isinstance(voice, dict) else voice
        )
        if name:
            return str(name)
    return None


def _wants_a_voice_to_copy(exc: Exception) -> bool:
    """Whether a refused phrase came from a model that only clones a voice.

    Qwen3-TTS Base has no speakers of its own: given a voice it answers 400
    "Base checkpoint does not support task_type='CustomVoice'", and it speaks
    only when sent a recording to copy (``ref_audio``) and what is said in it.
    """
    text = str(exc)
    return "400" in text and ("task_type" in text or "ref_audio" in text)


def _clone_settings(language: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """What to send a cloning model, and how the result names it.

    The voice to copy is the packaged FLEURS recording of the language asked
    for (English unless Russian was), sent as a data URL with its transcript.
    """
    import base64  # noqa: PLC0415

    clips = bench_audio()
    lang = "ru" if (language or "").lower() in ("ru", "russian") else "en"
    clip = clips[lang]
    audio = Path(clip["path"]).read_bytes()
    sent = {
        "task_type": "Base",
        "ref_audio": "data:audio/wav;base64," + base64.b64encode(audio).decode(),
        "ref_text": clip["text"],
    }
    shown = {"task_type": "Base", "ref_audio": f"packaged {Path(clip['path']).name}"}
    return sent, shown


def _one_speech(client: Any, base_url: str, body: dict, timeout: float) -> dict:
    """Speak one text; the length and rate of what came back. Raises on a refusal."""
    response = client.post(f"{base_url}/audio/speech", json=body, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"the engine refused the speech: {_refusal(response)}")
    facts = _wav_facts(response.content)
    return {
        "bytes": len(response.content),
        "audio_seconds": round(facts["seconds"], 3) if facts else None,
        "sample_rate": facts.get("sample_rate"),
    }


def _first_audio(client: Any, base_url: str, body: dict, timeout: float) -> float:
    """Seconds to the first byte of sound, asked for in the streaming form."""
    streamed = {
        **body,
        "stream": True,
        "stream_format": "audio",
        "response_format": "pcm",
    }
    started = time.monotonic()
    with client.stream(
        "POST", f"{base_url}/audio/speech", json=streamed, timeout=timeout
    ) as response:
        if response.status_code != 200:
            response.read()
            raise RuntimeError(_refusal(response))
        for chunk in response.iter_bytes():
            if chunk:
                return time.monotonic() - started
    raise RuntimeError("the stream ended before any sound")


def _audio_summary(
    kind: str, model: str, tests: list[dict], warmup: float | None
) -> dict[str, Any]:
    """The figures every audio kind shares: seconds a request and per second of sound."""
    seconds = [t["seconds"] for t in tests]
    mean = sum(seconds) / len(seconds)
    heard = [t["audio_seconds"] for t in tests if t.get("audio_seconds")]
    audio = sum(heard) / len(heard) if heard else None
    return {
        "tool": "spark-pulse",
        "kind": kind,
        "model": model,
        "seconds_per_item": round(mean, 3),
        "seconds_min": round(min(seconds), 3),
        "seconds_max": round(max(seconds), 3),
        "items_per_minute": round(60.0 / mean, 2) if mean else None,
        "items": len(seconds),
        "warmup_seconds": round(warmup, 3) if warmup is not None else None,
        "audio_seconds": round(audio, 2) if audio else None,
        "compute_seconds_per_audio_second": round(mean / audio, 3) if audio else None,
        "tests": tests,
    }


def _run_speech(record: dict, params: dict) -> dict:
    """Time speech through ``/v1/audio/speech`` on the record's run.

    One request after another; the length of each answer is read off its WAV
    header, so the figure an operator reads is seconds of work for a second of
    speech. With ``stream`` one more request asks for the streaming form and
    times its first byte of sound, which is what a voice assistant waits for.
    """
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    deployment, base_url = _audio_service(record, params)
    d = SPEECH_DEFAULTS
    count = max(1, min(int(params.get("requests") or d["requests"]), 50))
    warm = bool(params.get("warmup", d["warmup"]))
    stream = bool(params.get("stream", d["stream"]))
    timeout = float(params.get("timeout") or d["timeout"])
    texts = [str(params["text"])] if params.get("text") else list(SPEECH_TEXTS)
    settings: dict[str, Any] = {
        "response_format": str(params.get("response_format") or d["response_format"])
    }
    for key in ("voice", "language"):
        if params.get(key):
            settings[key] = str(params[key])

    try:
        with httpx.Client() as client:
            model = _served_name(client, base_url, deployment)
            if "voice" not in settings:
                voice = _first_voice(client, base_url)
                if voice:
                    settings["voice"] = voice

            clone: dict[str, Any] = {}

            def body(i: int) -> dict:
                return {
                    "model": model,
                    "input": texts[i % len(texts)],
                    **settings,
                    **clone,
                }

            def timed(i: int) -> dict:
                started = time.monotonic()
                made = _one_speech(client, base_url, body(i), timeout)
                return {
                    "seconds": round(time.monotonic() - started, 3),
                    "at": started,
                    **made,
                }

            logger.info(
                "Running speech benchmark: %d request(s) to %s as %s, %s",
                count,
                base_url,
                model,
                settings,
            )
            try:
                probe = timed(0)
            except RuntimeError as exc:
                # A model that only copies a voice is given one to copy,
                # unless the request said which voice or mode it wanted.
                if (
                    params.get("voice")
                    or params.get("task_type")
                    or not _wants_a_voice_to_copy(exc)
                ):
                    raise
                settings.pop("voice", None)
                sent, shown = _clone_settings(settings.get("language"))
                clone.update(sent)
                settings.update(shown)
                probe = timed(0)
            if warm:
                warmup = probe["seconds"]
                tests = [timed(i) for i in range(count)]
            else:
                warmup = None
                tests = [probe] + [timed(i) for i in range(1, count)]
            first, stream_error = None, None
            if stream:
                try:
                    first = _first_audio(client, base_url, body(0), timeout)
                except (
                    Exception
                ) as exc:  # noqa: BLE001 — a figure missing, not a failed run
                    stream_error = str(exc)[:300]
    except httpx.HTTPError as exc:
        raise RuntimeError(f"the engine at {base_url} did not answer: {exc}") from exc

    rates = [t["sample_rate"] for t in tests if t.get("sample_rate")]
    result = {
        **_audio_summary("speech", model, tests, warmup),
        "first_audio_seconds": round(first, 3) if first is not None else None,
        "sample_rate": rates[0] if rates else None,
        "settings": {**settings, "stream": stream},
        "prompt": texts[0] if len(texts) == 1 else " / ".join(texts),
    }
    if stream_error:
        result["stream_error"] = stream_error
    return result


def _one_transcription(
    client: Any,
    base_url: str,
    model: str,
    clip: dict,
    language: str,
    api: str,
    timeout: float,
) -> dict:
    """Transcribe the clip one way; what was heard. Raises on a refusal.

    ``api`` is ``transcriptions`` or ``chat``; the caller chose it.
    """
    audio = Path(clip["path"]).read_bytes()
    if api == "transcriptions":
        response = client.post(
            f"{base_url}/audio/transcriptions",
            data={"model": model, "language": language, "temperature": "0"},
            files={"file": (Path(clip["path"]).name, audio, "audio/wav")},
            timeout=timeout,
        )
        if response.status_code != 200:
            raise _ApiRefusal(response)
        return {"text": str(response.json().get("text") or "")}
    import base64  # noqa: PLC0415

    name = _LANGUAGE_NAMES.get(language, language)
    prompt = (
        f"Audio transcription. Language: {name}. Formatting: punctuation and "
        "capitalization. Output: transcript only."
    )
    data_url = "data:audio/wav;base64," + base64.b64encode(audio).decode()
    response = client.post(
        f"{base_url}/chat/completions",
        json={
            "model": model,
            "temperature": 0,
            "max_tokens": 1024,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "audio_url", "audio_url": {"url": data_url}},
                    ],
                }
            ],
        },
        timeout=timeout,
    )
    if response.status_code != 200:
        raise _ApiRefusal(response)
    message = response.json()["choices"][0]["message"]
    return {"text": str(message.get("content") or "")}


class _ApiRefusal(RuntimeError):
    """The engine answered, and not with a transcription."""

    def __init__(self, response: Any) -> None:
        super().__init__(f"the engine refused the transcription: {_refusal(response)}")
        self.status = int(response.status_code)


def _run_transcription(record: dict, params: dict) -> dict:
    """Time transcriptions of a packaged recording on the record's run.

    The recording is one of the two FLEURS clips the package carries, chosen by
    ``language``; what the engine heard is scored against what was said, so the
    result says how fast and how well. ``api: auto`` asks
    ``/v1/audio/transcriptions`` first and, when the engine says that is not
    how to ask it, a chat completion carrying the audio.
    """
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    deployment, base_url = _audio_service(record, params)
    d = TRANSCRIPTION_DEFAULTS
    clips = bench_audio()
    language = str(params.get("language") or d["language"])
    if language not in clips:
        raise RuntimeError(
            f"no packaged recording in {language}; a transcription benchmark "
            f"has: {', '.join(sorted(clips))}"
        )
    api = str(params.get("api") or d["api"])
    if api not in TRANSCRIPTION_APIS:
        raise RuntimeError(
            f"api must be one of {', '.join(TRANSCRIPTION_APIS)}, not {api!r}"
        )
    clip = clips[language]
    count = max(1, min(int(params.get("requests") or d["requests"]), 100))
    at_least = max(
        0.0, min(float(params.get("min_seconds", d["min_seconds"]) or 0), 600.0)
    )
    warm = bool(params.get("warmup", d["warmup"]))
    timeout = float(params.get("timeout") or d["timeout"])
    length = _wav_facts(Path(clip["path"]).read_bytes()).get("seconds")

    try:
        with httpx.Client() as client:
            model = _served_name(client, base_url, deployment)
            if api == "auto":
                try:
                    _one_transcription(
                        client,
                        base_url,
                        model,
                        clip,
                        language,
                        "transcriptions",
                        timeout,
                    )
                    api = "transcriptions"
                except _ApiRefusal as exc:
                    if exc.status not in _NOT_THIS_API:
                        raise
                    api = "chat"

            def timed() -> dict:
                started = time.monotonic()
                heard = _one_transcription(
                    client, base_url, model, clip, language, api, timeout
                )
                return {
                    "seconds": round(time.monotonic() - started, 3),
                    "at": started,
                    "audio_seconds": round(length, 3) if length else None,
                    "word_error_rate": round(
                        word_error_rate(clip["text"], heard["text"]), 4
                    ),
                    "text": heard["text"][:500],
                }

            logger.info(
                "Running transcription benchmark: %d request(s) to %s as %s, %s over %s",
                count,
                base_url,
                model,
                language,
                api,
            )
            warmup = timed()["seconds"] if warm else None
            began = time.monotonic()
            tests: list[dict] = []
            # As an embedding benchmark: the requests asked for, then more
            # until `min_seconds` have passed, never past the cap.
            while len(tests) < count or (
                time.monotonic() - began < at_least
                and len(tests) < TRANSCRIPTION_MAX_REQUESTS
            ):
                tests.append(timed())
    except httpx.HTTPError as exc:
        raise RuntimeError(f"the engine at {base_url} did not answer: {exc}") from exc

    rates = [t["word_error_rate"] for t in tests]
    return {
        **_audio_summary("transcription", model, tests, warmup),
        "api": api,
        "word_error_rate": round(sum(rates) / len(rates), 4),
        "settings": {"language": language, "api": api, "min_seconds": at_least},
        "prompt": clip["text"],
    }


# ── Decisions ────────────────────────────────────────────────────────────────

#: What a decision benchmark asks for when the request names nothing: every
#: packaged question in both languages, one a request, scored; then at least
#: twenty requests of ten questions about one state, for at least
#: ``min_seconds``, to time what a workflow asking many small things of one
#: record pays.
DECISION_DEFAULTS: dict[str, Any] = {
    "language": "all",
    "batch_size": 10,
    "latency_requests": 20,
    "min_seconds": 10,
    "warmup": True,
    "timeout": 300,
}

DECISION_LANGUAGES = ("all", "en", "ru")

#: The most batches one decision benchmark sends, asked for or not.
DECISION_MAX_BATCHES = 1000

#: The questions a decision benchmark asks, written for Spark Pulse in English
#: and Russian (MIT, as the package): a third of each kind, choice, noul and
#: score. Rows marked ``dev`` only fit the calibration temperatures; the
#: ``test`` rows are the ones scored. Yes/no questions are written as
#: statements, which every model tried reads the same way (Laya answers a
#: question phrased as one with 0 for anything).
BENCH_DECISION = (
    Path(__file__).resolve().parent.parent
    / "data"
    / "bench-decision"
    / "questions.jsonl"
)


def bench_decisions(language: str = "all") -> list[dict[str, Any]]:
    """The packaged questions, in ``language`` (``all`` for both)."""
    rows = [
        json.loads(line)
        for line in BENCH_DECISION.read_text("utf-8").splitlines()
        if line.strip()
    ]
    return [r for r in rows if language == "all" or r["lang"] == language]


def _decision_question(row: dict) -> dict[str, Any]:
    question: dict[str, Any] = {
        "type": row["type"],
        "instructions": row["instructions"],
    }
    if row.get("criteria") is not None:
        question["criteria"] = row["criteria"]
    return question


def _decision_keys(row: dict) -> list[str]:
    if row["type"] == "noul":
        return ["true", "false"]
    if row["type"] == "choice":
        return list(row["criteria"])
    return [str(i) for i in range(len(row["criteria"]))]


def decision_probabilities(row: dict, answer: Any) -> dict[str, float]:
    """An answer as ``{option: probability}`` over the question's options.

    Servers differ in shape: a bare number or ``{"probability": p}`` for a
    statement, ``{"probabilities": {...}}`` keyed by option for a choice, and
    keyed by level index or level name for a score.
    """
    keys = _decision_keys(row)
    if row["type"] == "noul":
        p: float | None = None
        if isinstance(answer, (int, float)):
            p = float(answer)
        elif isinstance(answer, dict):
            for key in ("noul", "probability", "value", "true", "p"):
                if isinstance(answer.get(key), (int, float)):
                    p = float(answer[key])
                    break
            given = answer.get("probabilities")
            if p is None and isinstance(given, dict):
                found = given.get("true", given.get("yes"))
                p = float(found) if isinstance(found, (int, float)) else None
        if p is None:
            raise RuntimeError(f"no probability in the answer to {row['id']}: {answer}")
        p = min(max(p, 0.0), 1.0)
        return {"true": p, "false": 1.0 - p}
    given = (answer or {}).get("probabilities") if isinstance(answer, dict) else None
    if not isinstance(given, dict):
        raise RuntimeError(f"no probabilities in the answer to {row['id']}: {answer}")
    if row["type"] == "score":
        levels = row["criteria"]
        given = {
            (str(int(k)) if str(k).isdigit() else str(levels.index(k))): v
            for k, v in given.items()
            if str(k).isdigit() or k in levels
        }
    total = sum(float(given.get(k) or 0.0) for k in keys)
    if total <= 0:
        raise RuntimeError(f"the answer to {row['id']} gives its options no weight")
    return {k: float(given.get(k) or 0.0) / total for k in keys}


def _tempered(probs: dict[str, float], temperature: float) -> dict[str, float]:
    logs = {k: math.log(max(v, 1e-12)) / temperature for k, v in probs.items()}
    top = max(logs.values())
    weights = {k: math.exp(v - top) for k, v in logs.items()}
    total = sum(weights.values())
    return {k: v / total for k, v in weights.items()}


def fit_temperature(rows: list[dict]) -> float:
    """The temperature that minimises log loss on ``rows`` (1.0 with none).

    A grid from 0.1 to about 23 in steps of 15%, which is fine enough for a
    figure shown to two places and needs no optimiser.
    """
    if not rows:
        return 1.0

    def loss(t: float) -> float:
        return -sum(
            math.log(max(_tempered(r["probs"], t)[r["gold"]], 1e-12)) for r in rows
        ) / len(rows)

    return min((0.1 * 1.15**i for i in range(40)), key=loss)


def decision_scores(rows: list[dict]) -> dict[str, float | None]:
    """Accuracy, Brier (summed over a question's options) and top-label ECE
    over ten equal bins, for rows of ``{"probs", "gold"}``."""
    if not rows:
        return {"accuracy": None, "brier": None, "ece": None}
    hits = brier = 0.0
    bins = [[0, 0.0, 0.0] for _ in range(10)]
    for row in rows:
        probs = row["probs"]
        top = max(probs, key=probs.get)
        hit = top == row["gold"]
        hits += hit
        brier += sum((p - (k == row["gold"])) ** 2 for k, p in probs.items())
        b = bins[min(int(probs[top] * 10), 9)]
        b[0] += 1
        b[1] += probs[top]
        b[2] += hit
    n = len(rows)
    ece = sum(abs(conf - hit) for count, conf, hit in bins if count) / n
    return {"accuracy": hits / n, "brier": brier / n, "ece": ece}


def _one_decision(
    client: Any, base_url: str, model: str, state: Any, questions: dict, timeout: float
) -> dict:
    """Ask ``questions`` about ``state``; the answers by question id."""
    response = client.post(
        f"{base_url}/systemone",
        json={"model": model, "state": state, "questions": questions},
        timeout=timeout,
    )
    if response.status_code != 200:
        raise RuntimeError(f"the engine refused the questions: {_refusal(response)}")
    answers = response.json().get("answers")
    if not isinstance(answers, dict) or set(answers) != set(questions):
        raise RuntimeError(
            f"the engine answered {sorted(answers or {})} for {sorted(questions)}"
        )
    return answers


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(int(len(ordered) * share), len(ordered) - 1)]


def _run_decision(record: dict, params: dict) -> dict:
    """Score and time a System 1 model through ``POST /v1/systemone``.

    Every packaged question of ``language`` is asked once, one a request, and
    its answer kept as probabilities. A temperature for each kind of question
    is fitted on the ``dev`` rows and applied to the ``test`` rows, so the
    result says how well the raw probabilities were calibrated and how well
    they could be; the run itself is not changed. Then batches of
    ``batch_size`` questions about one state are timed, at least
    ``latency_requests`` of them and for at least ``min_seconds``.
    """
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    deployment, base_url = _audio_service(record, params)
    d = DECISION_DEFAULTS
    language = str(params.get("language") or d["language"])
    if language not in DECISION_LANGUAGES:
        raise RuntimeError(
            f"language must be one of {', '.join(DECISION_LANGUAGES)}, not {language!r}"
        )
    rows = bench_decisions(language)
    batch_size = max(1, min(int(params.get("batch_size") or d["batch_size"]), 32))
    count = max(
        1, min(int(params.get("latency_requests") or d["latency_requests"]), 500)
    )
    at_least = max(
        0.0, min(float(params.get("min_seconds", d["min_seconds"]) or 0), 600.0)
    )
    warm = bool(params.get("warmup", d["warmup"]))
    timeout = float(params.get("timeout") or d["timeout"])
    pool = rows[:batch_size]
    batch = {f"q{i}": _decision_question(r) for i, r in enumerate(pool)}
    state = rows[0]["state"]

    try:
        with httpx.Client() as client:
            model = _served_name(client, base_url, deployment)
            logger.info(
                "Running decision benchmark: %d question(s) to %s as %s, then "
                "batches of %d",
                len(rows),
                base_url,
                model,
                batch_size,
            )
            warmup = None
            if warm:
                started = time.monotonic()
                _one_decision(
                    client,
                    base_url,
                    model,
                    state,
                    {"q": _decision_question(rows[0])},
                    timeout,
                )
                warmup = time.monotonic() - started
            answered: list[dict] = []
            tests: list[dict] = []
            for row in rows:
                started = time.monotonic()
                answer = _one_decision(
                    client,
                    base_url,
                    model,
                    row["state"],
                    {"q": _decision_question(row)},
                    timeout,
                )["q"]
                took = time.monotonic() - started
                tests.append({"seconds": round(took, 4), "at": started})
                answered.append({**row, "probs": decision_probabilities(row, answer)})
            batches: list[float] = []
            began = time.monotonic()
            while len(batches) < count or (
                time.monotonic() - began < at_least
                and len(batches) < DECISION_MAX_BATCHES
            ):
                started = time.monotonic()
                _one_decision(client, base_url, model, state, batch, timeout)
                batches.append(time.monotonic() - started)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"the engine at {base_url} did not answer: {exc}") from exc

    dev = [r for r in answered if r["split"] == "dev"]
    scored = [r for r in answered if r["split"] == "test"]
    temperatures = {
        kind: round(fit_temperature([r for r in dev if r["type"] == kind]), 3)
        for kind in ("choice", "noul", "score")
    }
    raw = decision_scores(scored)
    calibrated = decision_scores(
        [{**r, "probs": _tempered(r["probs"], temperatures[r["type"]])} for r in scored]
    )

    def share(kind: str) -> float | None:
        found = decision_scores([r for r in scored if r["type"] == kind])["accuracy"]
        return round(found, 4) if found is not None else None

    def two(value: float | None, places: int = 4) -> float | None:
        return round(value, places) if value is not None else None

    seconds = [t["seconds"] for t in tests]
    mean = sum(seconds) / len(seconds)
    return {
        "tool": "spark-pulse",
        "kind": "decision",
        "model": model,
        "api": "systemone",
        "seconds_per_item": round(_percentile(seconds, 0.5), 4),
        "seconds_min": round(min(seconds), 4),
        "seconds_max": round(max(seconds), 4),
        "items_per_minute": round(60.0 / mean, 1) if mean else None,
        "items": len(seconds),
        "warmup_seconds": round(warmup, 3) if warmup is not None else None,
        "questions_scored": len(scored),
        "questions_dev": len(dev),
        "accuracy": two(raw["accuracy"]),
        "accuracy_choice": share("choice"),
        "accuracy_noul": share("noul"),
        "accuracy_score": share("score"),
        "brier": two(raw["brier"]),
        "brier_calibrated": two(calibrated["brier"]),
        "ece": two(raw["ece"]),
        "ece_calibrated": two(calibrated["ece"]),
        "temperatures": temperatures,
        "question_seconds_p50": round(_percentile(seconds, 0.5), 4),
        "question_seconds_p95": round(_percentile(seconds, 0.95), 4),
        "batch_seconds_p50": round(_percentile(batches, 0.5), 4),
        "batch_seconds_p95": round(_percentile(batches, 0.95), 4),
        "batch_size": len(batch),
        "settings": {
            "language": language,
            "batch_size": len(batch),
            "latency_requests": len(batches),
            "min_seconds": at_least,
        },
        "tests": tests,
    }


# ── Music ────────────────────────────────────────────────────────────────────

#: What a music benchmark asks for when the request names nothing: one song of
#: thirty seconds with a verse and a chorus. A song takes from a dozen seconds
#: (ACE-Step, turbo) to four minutes (MiniMax Music 3) on a GB10, so there is
#: no warm-up but on ACE-Step, whose first song loads its models. ``lyrics:
#: ""`` asks for an instrumental.
MUSIC_DEFAULTS: dict[str, Any] = {
    "requests": 1,
    "warmup": False,
    "seconds": 30,
    "timeout": 1800,
    "prompt": "An upbeat indie pop song with bright female vocals, jangly guitar "
    "and a steady drum groove",
    "lyrics": "[Verse]\nPaper boats along the gutter line\nCarry all the plans "
    "I left behind\n[Chorus]\nLet the rain come down, I'm not in a hurry\n"
    "Every drop a drum, every step a story",
}

#: MiniMax Music 3 counts what it makes in audio frames, 25 a second; asked
#: for none it writes a song of the length it chooses.
_MUSIC_FRAMES_PER_SECOND = 25

#: How often a song job on ACE-Step is asked whether it is done.
MUSIC_POLL_SECONDS = 2.0

#: The engine whose songs are jobs of its own API rather than OpenAI's speech.
_SONG_JOB_ENGINES = frozenset({"ace-step"})


def _music_settings(params: dict) -> dict[str, Any]:
    """What one song asks for: the caller's values over the defaults."""
    d = MUSIC_DEFAULTS
    lyrics = params.get("lyrics", d["lyrics"])
    return {
        "prompt": str(params.get("prompt") or d["prompt"]),
        "lyrics": str(lyrics or ""),
        "seconds": max(5, min(int(params.get("seconds") or d["seconds"]), 600)),
    }


def _one_song_speech(
    client: Any, base_url: str, model: str, s: dict, timeout: float
) -> dict:
    """One song through ``/v1/audio/speech`` (vLLM-Omni): lyrics in, WAV out."""
    body = {
        "model": model,
        "input": s["lyrics"] or "[Intro]\n[Instrumental]\n[Outro]",
        "instructions": s["prompt"],
        "response_format": "wav",
        "max_new_tokens": s["seconds"] * _MUSIC_FRAMES_PER_SECOND,
    }
    response = client.post(f"{base_url}/audio/speech", json=body, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"the engine refused the song: {_refusal(response)}")
    facts = _wav_facts(response.content)
    return {"bytes": len(response.content), "audio_seconds": facts.get("seconds")}


def _one_song_job(client: Any, root: str, s: dict, timeout: float) -> dict:
    """One song as an ACE-Step job: released, polled, fetched.

    ``root`` is the server's own root; ACE-Step's routes are not under /v1.
    """
    body = {
        "prompt": s["prompt"],
        "lyrics": s["lyrics"] or "[Instrumental]",
        "audio_duration": s["seconds"],
        "inference_steps": 8,
        "audio_format": "wav",
        "thinking": True,
        "batch_size": 1,
    }
    released = client.post(f"{root}/release_task", json=body, timeout=120)
    if released.status_code != 200:
        raise RuntimeError(f"the engine refused the song: {_refusal(released)}")
    task = (released.json().get("data") or {}).get("task_id")
    if not task:
        raise RuntimeError(
            f"the engine took the song but named no task: {str(released.text)[:300]}"
        )
    deadline = time.monotonic() + timeout
    while True:
        polled = client.post(
            f"{root}/query_result", json={"task_id_list": [task]}, timeout=60
        )
        item = ((polled.json() or {}).get("data") or [{}])[0]
        status = item.get("status")
        if status == 1:
            break
        if status == 2:
            raise RuntimeError(f"the song failed: {str(item)[:300]}")
        if time.monotonic() > deadline:
            raise RuntimeError(f"the song was not done after {timeout:.0f} s")
        time.sleep(MUSIC_POLL_SECONDS)
    made = json.loads(item.get("result") or "[]")
    path = str((made[0] if made else {}).get("file") or "")
    if not path:
        raise RuntimeError(f"the song ended and named no file: {str(item)[:300]}")
    fetched = client.get(
        path if path.startswith("http") else f"{root}{path}", timeout=120
    )
    if fetched.status_code != 200:
        raise RuntimeError(f"the song could not be fetched: {_refusal(fetched)}")
    facts = _wav_facts(fetched.content)
    return {"bytes": len(fetched.content), "audio_seconds": facts.get("seconds")}


def _run_music(record: dict, params: dict) -> dict:
    """Time songs on the record's run, through whichever API its engine has.

    vLLM-Omni (MiniMax Music 3) answers ``/v1/audio/speech`` with the lyrics as
    the input and the style as instructions; ACE-Step takes a job at its root.
    What a song came back as is read off its WAV, since neither makes exactly
    the length asked for.
    """
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    deployment, base_url = _audio_service(record, params)
    d = MUSIC_DEFAULTS
    settings = _music_settings(params)
    count = max(1, min(int(params.get("requests") or d["requests"]), 10))
    timeout = float(params.get("timeout") or d["timeout"])
    job = str(deployment.get("engine") or "") in _SONG_JOB_ENGINES
    # ACE-Step loads its models on the first song (about 80 s on a GB10) and
    # then makes one in a dozen seconds, so its first is thrown away by
    # default; a MiniMax song takes minutes and its first is not.
    warm = bool(params.get("warmup", job or d["warmup"]))
    root = base_url[: -len("/v1")] if base_url.endswith("/v1") else base_url

    try:
        with httpx.Client() as client:
            model = (
                str(deployment.get("served_model") or deployment.get("model") or "")
                if job
                else _served_name(client, base_url, deployment)
            )

            def timed() -> dict:
                started = time.monotonic()
                made = (
                    _one_song_job(client, root, settings, timeout)
                    if job
                    else _one_song_speech(client, base_url, model, settings, timeout)
                )
                if made.get("audio_seconds"):
                    made["audio_seconds"] = round(made["audio_seconds"], 2)
                return {
                    "seconds": round(time.monotonic() - started, 2),
                    "at": started,
                    **made,
                }

            logger.info(
                "Running music benchmark: %d song(s) to %s over %s, %s s",
                count,
                root if job else base_url,
                "a job" if job else "speech",
                settings["seconds"],
            )
            warmup = timed()["seconds"] if warm else None
            tests = [timed() for _ in range(count)]
    except httpx.HTTPError as exc:
        raise RuntimeError(f"the engine at {base_url} did not answer: {exc}") from exc

    return {
        **_audio_summary("music", model, tests, warmup),
        "api": "task" if job else "speech",
        "settings": {
            "seconds": settings["seconds"],
            "instrumental": not settings["lyrics"],
            "api": "task" if job else "speech",
        },
        "prompt": settings["prompt"],
    }


def _install_command(prefix: str | None = None) -> str:
    """What an operator runs to get the tool, said everywhere it is missing.

    An install made by ``uv tool`` has no pip and is changed through uv, which
    leaves its receipt in the environment. ``uv tool install`` replaces the
    extras it had, so the PostgreSQL driver is named again when it is there.
    Any other install names the interpreter running the control plane: a bare
    ``pip`` is refused on DGX OS, and may belong to another Python than this one.
    """
    if (Path(prefix or sys.prefix) / "uv-receipt.toml").is_file():
        postgres = importlib.util.find_spec("psycopg") is not None
        extras = "benchmarking,postgres" if postgres else "benchmarking"
        return f"uv tool install 'spark-pulse[{extras}]'"
    return f"{sys.executable} -m pip install 'spark-pulse[benchmarking]'"


INSTALL_COMMAND = _install_command()


def tool_status() -> dict[str, Any]:
    """Whether llama-benchy can run here, and how to get it when it cannot.

    Asked before a benchmark starts, so the launcher can say "install this"
    at the click rather than the run failing in the background a moment
    later where only the server log said why.
    """
    try:
        import llama_benchy  # noqa: F401,PLC0415
    except ImportError:
        return {
            "available": False,
            "reason": "llama-benchy is not installed on the control plane",
            "install": INSTALL_COMMAND,
        }
    return {"available": True, "reason": "", "install": INSTALL_COMMAND}


#: How often a running tool is checked for a request to stop it.
CANCEL_POLL_SECONDS = 2.0


class BenchmarkCancelled(RuntimeError):
    """A benchmark was asked to stop and did."""


def cancel_benchmark(benchmark_id: str) -> bool:
    """Ask a running benchmark to stop; ``True`` when there was one to ask.

    The request is a field on the stored record, so it reaches a benchmark
    another replica is running: that process reads it between polls and ends
    the tool.
    """
    with _transaction():
        record = _get_row(benchmark_id)
        if record is None or record.get("status") not in ACTIVE_STATUSES:
            return False
        record["cancel_requested"] = True
        _upsert_row(record)
        _cache_put(record)
    return True


def _cancel_requested(benchmark_id: str) -> bool:
    if not benchmark_id:
        return False
    try:
        with _transaction():
            record = _get_row(benchmark_id)
    except Exception:  # noqa: BLE001 - an unreadable record is not a request
        return False
    return bool(record and record.get("cancel_requested"))


def _run_tool(
    cmd: list[str], timeout: int, benchmark_id: str
) -> subprocess.CompletedProcess:
    """Run the benchmark tool to its end, to ``timeout``, or until asked to stop.

    ``subprocess.TimeoutExpired`` when it ran too long; ``BenchmarkCancelled``
    after it was ended on request.
    """
    started = time.monotonic()
    process = subprocess.Popen(  # noqa: S603 - a fixed argv of our own
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    while True:
        try:
            out, err = process.communicate(timeout=CANCEL_POLL_SECONDS)
            return subprocess.CompletedProcess(cmd, process.returncode, out, err)
        except subprocess.TimeoutExpired:
            pass
        if time.monotonic() - started > timeout:
            process.kill()
            process.communicate()
            raise subprocess.TimeoutExpired(cmd, timeout)
        if _cancel_requested(benchmark_id):
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise BenchmarkCancelled("the benchmark was cancelled")


def _run_llama_benchy(record: dict, params: dict) -> dict:
    """Run llama-benchy against the deployment the record names, and summarise.

    The endpoint is the deployment's own: its port from the record (a request
    may override it), on the node rank zero runs on — this machine over
    loopback when that is here, the node's address when it is a peer, which
    is the same answer the readiness probe is given.
    """
    # A plain import is the availability check: nothing is called on the
    # module (the tool runs as a subprocess), and an import failure is the one
    # signal that survives every way the package can be absent.
    try:
        import llama_benchy  # noqa: F401,PLC0415
    except ImportError:
        raise RuntimeError(
            f"llama-benchy is not installed. Install it with: {INSTALL_COMMAND}"
        ) from None
    from spark_pulse import tools  # noqa: PLC0415 — the switched package

    deployment = tools.deploy_dispatch.get_deployment(record.get("deployment_id", ""))
    deployment = deployment or {}
    port = int(params.get("port") or deployment.get("port") or 8000)
    base_url = f"http://{tools.readiness.api_host_of(deployment)}:{port}/v1"
    run_params = dict(params)
    run_params.setdefault("model", deployment.get("model") or "")
    run_params.setdefault("served_model", deployment.get("served_model") or "")
    if not run_params.get("tokenizer"):
        run_params["tokenizer"] = _tokenizer_repo(str(run_params["model"]))

    fd, out_path = tempfile.mkstemp(prefix="spark-pulse-benchy-", suffix=".json")
    os.close(fd)
    fd, progress_path = tempfile.mkstemp(prefix="spark-pulse-benchy-", suffix=".jsonl")
    os.close(fd)
    try:
        cmd = _benchy_command(
            base_url,
            out_path,
            run_params,
            progress_path=progress_path,
            engine=str(deployment.get("engine") or ""),
        )
        logger.info("Running benchmark: %s", " ".join(cmd))
        try:
            with _ProgressWatcher(
                str(record.get("benchmark_id") or ""),
                progress_path,
                _planned_requests(run_params),
            ):
                done = _run_tool(
                    cmd,
                    int(params.get("timeout", BENCHY_DEFAULTS["timeout"])),
                    str(record.get("benchmark_id") or ""),
                )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"llama-benchy did not finish within {exc.timeout:.0f}s"
            ) from exc
        events = _progress_events(progress_path)
        if done.returncode != 0:
            # The tool reports a refused request on stdout and its libraries
            # warn on stderr, so the reason is the end of both, not of one.
            tail = [
                line
                for stream in (done.stdout, done.stderr)
                for line in (stream or "").strip().splitlines()[-4:]
            ]
            raise RuntimeError(
                f"llama-benchy exited {done.returncode}: " + " | ".join(tail)
            )
        try:
            with open(out_path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"llama-benchy wrote no readable result: {exc}") from exc
    finally:
        for path in (out_path, progress_path):
            try:
                os.unlink(path)
            except OSError:
                pass
    if not isinstance(raw, dict):
        raise RuntimeError("llama-benchy result is not a JSON object")
    summary = _summarize_benchy(raw)
    if benchmark_figures.headline(summary, "chat") is None:
        # The tool exits 0 when every request failed and writes a report whose
        # figures are all empty. That is not a benchmark that completed.
        raise RuntimeError(
            "every request failed, so nothing was measured: "
            + _failure_reason(done.stdout or "", events)
        )
    summary["token_counting"] = _token_counting(done.stdout or "")
    return summary


# ── Which driver measures which kind ─────────────────────────────────────────

#: One row per kind a benchmark can measure: what a run serves, and the
#: function that measures it. A driver takes the benchmark record and the
#: request's ``params`` and returns the ``results`` dict, raising with a
#: sentence an operator can act on when the engine refuses.
#:
#: This table is the whole routing. `benchmark_kind` (and through it the
#: router's 409 and the MCP tool) offers exactly the kinds named here, and
#: `execute_benchmark` calls the row's function. A kind with no row — none,
#: today — is refused with `no_driver_reason`. To measure a new kind: write
#: ``_run_<kind>(record, params) -> dict`` above, add its row, give the mock
#: twin canned results, and add the kind to ``benchmarkKind`` in the console.
DRIVERS: dict[str, Callable[[dict, dict], dict]] = {
    "chat": _run_llama_benchy,
    "image": functools.partial(_run_media, kind="image"),
    "video": functools.partial(_run_media, kind="video"),
    "embedding": _run_embedding,
    "speech": _run_speech,
    "transcription": _run_transcription,
    "music": _run_music,
    "decision": _run_decision,
}


def list_benchmarks() -> list[dict]:
    """Return all benchmarks sorted by started_at descending."""
    global _bench_cache_dirty

    with _bench_cache_lock:
        records = _load()
        kept = _purge_expired(records)
        _bench_cache.clear()
        _bench_cache.update({b["benchmark_id"]: b for b in kept})
        _bench_cache_dirty = False
        listed = sorted(
            _bench_cache.values(),
            key=lambda b: b.get("started_at", ""),
            reverse=True,
        )

    # The purge is *offered*, never waited for: reading is not the moment to
    # insist on housekeeping. The expired records are already absent from the
    # answer, and the next attempt will take them.
    if len(kept) != len(records):
        surviving = {b["benchmark_id"] for b in kept}
        for record in records:
            if record["benchmark_id"] in surviving:
                continue
            try:
                _delete_row(record["benchmark_id"], timeout=0)
            except FileLockTimeout:
                logger.debug(
                    "benchmark %s is past retention but the store is busy; "
                    "leaving it for the next sweep",
                    record["benchmark_id"],
                )
                break

    return listed


def get_benchmark(benchmark_id: str) -> dict | None:
    """Return a single benchmark by ID, or None if not found."""
    with _bench_cache_lock:
        _ensure_cache_loaded()
        return _bench_cache.get(benchmark_id)


def delete_benchmark(benchmark_id: str) -> bool:
    """Remove one benchmark for good. ``False`` when there was nothing to remove.

    Two stores have to agree for a delete to *look* like one: the row and the
    point-read cache every read path answers from. Dropping only the row leaves
    ``get_benchmark`` and ``list_benchmarks`` still returning the record until
    something else happens to mark the cache dirty — a delete an operator
    watched succeed and then watched undo itself.

    The row goes first, and the cache entry after it, under the cache lock but
    *not* holding that lock across the write. The order is what makes the
    sequence safe against a concurrent reader: ``_ensure_cache_loaded`` and
    ``list_benchmarks`` both hold the cache lock across load-and-populate, so
    the eviction below either lands before such a reader starts (and its load
    then misses the deleted row) or after it finishes (and evicts what it just
    put there). Holding the cache lock over ``_delete_row`` instead would
    serialise every read behind the write mutex.

    One entry, not :func:`_reset_cache`: reloading ninety days of history to
    learn that one record is gone is the cost the per-row writes exist to
    avoid — the same reasoning as :func:`_cache_put`.
    """
    removed = _delete_row(benchmark_id)
    with _bench_cache_lock:
        _bench_cache.pop(benchmark_id, None)
    if removed:
        logger.info("Deleted benchmark %s", benchmark_id)
    return removed


def get_benchmarks_for_recipe(recipe_id: str) -> list[dict]:
    """Return all benchmarks for a specific recipe, sorted by date descending."""
    with _bench_cache_lock:
        _ensure_cache_loaded()
        return [b for b in _bench_cache.values() if b.get("recipe_id") == recipe_id]


def get_recipe_latest(recipe_id: str) -> dict | None:
    """Return the latest benchmark of a recipe that measured something, or None."""
    with _bench_cache_lock:
        _ensure_cache_loaded()
        recipes = [b for b in _bench_cache.values() if b.get("recipe_id") == recipe_id]
        for b in sorted(recipes, key=lambda x: x.get("started_at", ""), reverse=True):
            if benchmark_figures.usable(b):
                return b
        return None


def latest_rows(benchmarks: Iterable[dict]) -> dict[str, dict]:
    """The newest benchmark that measured something, of each recipe on each engine.

    Keyed by recipe id for the newest of a recipe, as it always was, so a
    reader that looks a recipe up finds what it found before. A recipe that
    was also measured on another engine has that engine's newest result too,
    keyed ``<recipe id>@<engine>``: FLUX.2 klein on SGLang and on vLLM-Omni
    are two rows, where the later run used to replace the earlier.

    A result from before a benchmark named its engine (no ``engine`` in its
    results) stands for its recipe only while no result names one: it cannot
    be told from the engines that do, and a stale row beside them would read
    as a third engine.
    """
    newest: dict[tuple[str, str], dict] = {}
    for b in benchmarks:
        rid = b.get("recipe_id")
        # One that measured nothing is not the newest result of its recipe.
        if not rid or not benchmark_figures.usable(b):
            continue
        key = (rid, str(b["results"].get("engine") or ""))
        if key not in newest or b.get("started_at", "") > newest[key].get(
            "started_at", ""
        ):
            newest[key] = b
    named = {rid for rid, engine in newest if engine}
    rows = sorted(
        (
            (rid, engine, b)
            for (rid, engine), b in newest.items()
            if engine or rid not in named
        ),
        key=lambda row: row[2].get("started_at", ""),
        reverse=True,
    )
    latest: dict[str, dict] = {}
    for rid, engine, b in rows:
        latest[rid if rid not in latest else f"{rid}@{engine}"] = b
    return latest


def get_latest_by_recipe() -> dict[str, dict]:
    """The summary's rows: see `latest_rows`."""
    with _bench_cache_lock:
        _ensure_cache_loaded()
        return latest_rows(list(_bench_cache.values()))


def mixed_kinds_reason(runs: Any) -> str | None:
    """Why ``runs`` cannot be compared, when they measured different kinds.

    A picture's seconds beside a model's tokens is not a comparison, and the
    figures every kind shares (memory, power, time to ready) would line up as
    if it were. Results from before a benchmark named its kind are chat.
    """
    kinds = sorted({str((b.get("results") or {}).get("kind") or "chat") for b in runs})
    if len(kinds) < 2:
        return None
    return (
        f"these benchmarks measured different kinds ({', '.join(kinds)}); "
        "compare runs of one kind"
    )


def compare_runs(ids: list[str], base_id: str | None = None) -> dict | None:
    """Compare benchmarks of one kind, figure by figure, against a base.

    Returns the runs (each with its view) and the comparison of
    `benchmark_figures.compare`. Returns None if any run is not found. Raises
    ``ValueError`` when the runs measured different kinds, when one of them is
    still measuring, failed or measured nothing (it has no figures to set
    beside), or when ``base_id`` is not one of them.
    """
    with _bench_cache_lock:
        _ensure_cache_loaded()
        runs: dict[str, dict] = {}
        for bid in ids:
            b = _bench_cache.get(bid)
            if b is None:
                return None
            runs[bid] = b
        everything = list(_bench_cache.values())

    if len(runs) < 2:
        return None
    return build_comparison(runs, everything, base_id)


def build_comparison(
    runs: dict[str, dict], everything: Iterable[dict], base_id: str | None = None
) -> dict:
    """The comparison of ``runs``, shared with the simulation twin."""
    reason = mixed_kinds_reason(runs.values())
    if reason:
        raise ValueError(reason)
    if base_id is not None and base_id not in runs:
        raise ValueError(f"base_id {base_id} is not one of the benchmarks compared")
    for rid, b in runs.items():
        state = benchmark_figures.state_of(b)
        if state == "measuring":
            raise ValueError(
                f"benchmark {rid} is still measuring, so there is nothing to "
                "compare yet"
            )
        if state == "failed":
            raise ValueError(f"benchmark {rid} failed, so there is nothing to compare")
        if state == "nothing":
            raise ValueError(
                f"benchmark {rid} measured nothing, so there is nothing to compare"
            )
    viewed = {r["benchmark_id"]: r for r in benchmark_figures.present(everything)}
    return {
        "runs": {rid: viewed[rid] for rid in runs},
        "run_ids": list(runs),
        "kind": benchmark_figures.kind_of(next(iter(runs.values())).get("results")),
        **benchmark_figures.compare(runs, base_id),
    }
