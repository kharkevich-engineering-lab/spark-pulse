"""Copy what a run needs to its nodes before any rank starts.

A run on a node other than the control node used to start whether or not that
node held the model: the pre-flight warned, the operator was told to copy it
by hand (``POST /api/models/{id}/sync``), and a deploy made without doing so
launched a container with no files — an engine that fetches for itself
downloaded them a second time, an engine that runs offline failed at load. The
deploy now does the copy itself, as the step before the ranks are created, the
way it pulls a missing engine image.

The rules:

* **Only what the control node holds is copied, and only to nodes that lack
  it.** The source is this machine's verified copy (:func:`models.presence`
  reports it); a repository the catalogue does not list is skipped without
  asking any node, because the plan already called it present on the strength
  of the nodes' own copies. A run that stays on the control node asks nothing.
* **Only nodes whose rank loads a model.** An engine whose workers are servers
  (llama.cpp over RPC) loads on rank zero alone, so only that node counts.
* **Finding out never fails the deploy.** A node that cannot be asked, a
  catalogue that cannot be read, a copy here that does not verify: each is a
  warning on the run, and the start goes on as it did before this existed.
  Only a copy that was *attempted* and did not land fails it.
* **One copy of a repository at a time.** Two runs that need the same
  repository on the same node would write the same staging directory; the
  second waits and then finds the node verified.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from spark_pulse import tools
from spark_pulse.agent.leadership import NotLeader
from spark_pulse.tools.backends.docker import state
from spark_pulse.tools.events import EventType
from spark_pulse.tools.runtime_errors import NativeRuntimeError
from spark_pulse.tools import run_state

logger = logging.getLogger(__name__)

VERIFIED = "verified"

#: How often a copy in flight stamps the record's ``progress_at``. A copy runs
#: outside the lifecycle lock for as long as the bytes take, and a ``pulling``
#: record with no stamp for :data:`lifecycle.ABANDONED_AFTER_SECONDS` is
#: settled as abandoned by the leader.
HEARTBEAT_SECONDS = 15.0

#: How often a copy waiting for another run's copy of the same repository
#: looks at its own cancel flag.
LOCK_POLL_SECONDS = 1.0


class CopyCancelled(RuntimeError):
    """A stop or delete reached the run while its files were being copied."""


@dataclass(frozen=True)
class Copy:
    """One repository one node lacks. ``bytes_expected`` is 0 when unknown."""

    repo: str
    node: str
    bytes_expected: int = 0


# ── Cancellation ─────────────────────────────────────────────────────────────
#
# One flag per copy *step*, not per deployment id: a stop cannot interrupt a
# transfer in flight, so the thread that owns it may still be there when the
# same run is deployed again under the same id. It keeps the flag it was
# started with, which stays set, and the new attempt registers its own.

_cancels: dict[str, threading.Event] = {}
_cancels_lock = threading.Lock()


def _register(deployment_id: str) -> threading.Event:
    flag = threading.Event()
    with _cancels_lock:
        _cancels[deployment_id] = flag
    return flag


def _unregister(deployment_id: str, flag: threading.Event) -> None:
    with _cancels_lock:
        if _cancels.get(deployment_id) is flag:
            del _cancels[deployment_id]


def cancel(deployment_id: str) -> bool:
    """Ask this run's copy step to stop before anything starts. False if none."""
    with _cancels_lock:
        flag = _cancels.get(deployment_id)
    if flag is None:
        return False
    flag.set()
    return True


def is_active(deployment_id: str) -> bool:
    """Whether a copy step for this run is in flight right now."""
    with _cancels_lock:
        return deployment_id in _cancels


# ── One copy of a repository at a time ───────────────────────────────────────

_repo_locks: dict[str, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


def _repo_lock(repo: str) -> threading.Lock:
    with _repo_locks_guard:
        return _repo_locks.setdefault(repo, threading.Lock())


# ── What has to be copied ────────────────────────────────────────────────────


def _is_control(address: str, control_addresses: set[str]) -> bool:
    if not address or address in control_addresses:
        return True
    try:
        return bool(tools.node_service.is_local_address(address))
    except Exception:  # noqa: BLE001 — cannot tell: treated as a peer and asked
        return False


def _control_addresses() -> set[str]:
    try:
        # registry-all: the control node is the source whatever its admission state
        records = tools.node_registry.list_nodes()
    except Exception:  # noqa: BLE001 — no registry: the local-address rule answers
        return set()
    return {str(r.address) for r in records if r.is_control_plane and r.address}


def loading_peers(plan_obj: state.DeployPlan) -> list[str]:
    """The run's nodes that load a model and are not the control node.

    Every rank loads, except on an engine whose workers serve rather than
    rendezvous (``rpc_port``): there rank zero is the only one that does.
    """
    control = _control_addresses()
    peers: list[str] = []
    for rank_plan in plan_obj.rank_plans:
        if plan_obj.rpc_port and not rank_plan.is_head:
            continue
        node = str(rank_plan.node or "")
        if _is_control(node, control) or node in peers:
            continue
        peers.append(node)
    return peers


def repositories(plan_obj: state.DeployPlan) -> list[str]:
    """The model, then each repository the recipe's ``downloads`` names."""
    repos: list[str] = []
    for repo in [plan_obj.model, *(d.get("repo") for d in plan_obj.downloads or [])]:
        repo = str(repo or "").strip()
        if repo and repo != "unknown" and repo not in repos:
            repos.append(repo)
    return repos


def needed(plan_obj: state.DeployPlan) -> tuple[list[Copy], list[str]]:
    """``(copies, warnings)``: what this run's nodes lack that is held here.

    Never raises. Whatever could not be found out is a warning and no copy.
    """
    try:
        return _needed(plan_obj)
    except Exception as exc:  # noqa: BLE001 — a question, never a refusal
        logger.warning(
            "could not check what %s needs copied to its nodes: %s",
            plan_obj.deployment_id,
            exc,
        )
        return [], [
            "could not check whether the run's nodes hold its files "
            f"({exc}); nothing was copied to them before the start"
        ]


def _needed(plan_obj: state.DeployPlan) -> tuple[list[Copy], list[str]]:
    peers = loading_peers(plan_obj)
    if not peers:
        return [], []
    copies: list[Copy] = []
    warnings: list[str] = []
    for repo in repositories(plan_obj):
        try:
            held = tools.models.get_model(repo) is not None
        except Exception as exc:  # noqa: BLE001 — the catalogue is best effort
            logger.debug("model catalogue unavailable for %s: %s", repo, exc)
            continue
        if not held:
            # Not here to copy from. The plan has already judged it by the
            # nodes' own copies, and asking them again changes nothing.
            continue
        try:
            report = tools.models.presence(repo, list(peers))
        except Exception as exc:  # noqa: BLE001 — unknown is not a refusal
            logger.warning("could not ask %s for %s: %s", ", ".join(peers), repo, exc)
            warnings.append(
                f"could not ask {', '.join(peers)} whether {repo} is there "
                f"({exc}); nothing was copied before the start"
            )
            continue
        local = report.get("local_report") or {}
        fallback_bytes = int(local.get("bytes_expected") or 0)
        lacking: list[Copy] = []
        for row in report.get("nodes") or []:
            node = str(row.get("node") or "")
            if row.get("error"):
                logger.warning(
                    "could not ask %s for %s: %s", node, repo, row.get("error")
                )
                warnings.append(
                    f"could not ask {node} whether {repo} is there "
                    f"({row['error']}); nothing was copied to it before the start"
                )
            elif str(row.get("state") or "") != VERIFIED:
                size = int(row.get("bytes_expected") or 0) or fallback_bytes
                lacking.append(Copy(repo, node, size))
        if lacking and not report.get("local"):
            # The catalogue lists it, and the copy here does not verify: a
            # broken source is not spread, and the start is today's.
            where = ", ".join(c.node for c in lacking)
            status = report.get("local_state") or "not verified"
            warnings.append(
                f"{repo} is not on {where}, and the copy on the control node is "
                f"{status}, so nothing was copied before the start"
            )
            continue
        copies.extend(lacking)
    return copies, warnings


# ── Doing it ─────────────────────────────────────────────────────────────────


def _size(count: int) -> str:
    return f"{count / 1e9:.1f} GB" if count else "size unknown"


def describe(copies: list[Copy]) -> list[dict[str, Any]]:
    """The copies as the record carries them while they run."""
    return [
        {"repo": c.repo, "node": c.node, "bytes_expected": c.bytes_expected}
        for c in copies
    ]


def _in_flight(record: dict[str, Any]) -> bool:
    return run_state.is_in_flight(record)


def _heartbeat(
    deployment_id: str, done: threading.Event, deposed: list[BaseException]
) -> None:
    while not done.wait(HEARTBEAT_SECONDS):
        try:
            state.touch_progress(deployment_id)
        except NotLeader as exc:
            deposed.append(exc)
            return
        except Exception as exc:  # noqa: BLE001 — a stamp is best effort
            logger.debug("could not stamp progress on %s: %s", deployment_id, exc)


def run(
    plan_obj: state.DeployPlan,
    copies: list[Copy],
    warnings: list[str],
    torn_down: Callable[[], bool],
) -> None:
    """Copy every repository to the nodes that lack it, one repository at a time.

    Returns when every copy landed and verified. Raises
    :class:`NativeRuntimeError` naming the repository, the node and the error
    when one did not, and :class:`CopyCancelled` when a stop or delete reached
    the run — checked between repositories, because a transfer in flight
    cannot be interrupted and is left to finish as a copy of the model on that
    node. ``NotLeader`` passes through.
    """
    dep_id = plan_obj.deployment_id
    flag = _register(dep_id)
    done = threading.Event()
    deposed: list[BaseException] = []
    ticker = threading.Thread(
        target=_heartbeat,
        args=(dep_id, done, deposed),
        name=f"native-copy-beat-{dep_id}",
        daemon=True,
    )
    ticker.start()

    def _cancelled() -> bool:
        return flag.is_set() or torn_down()

    note = describe(copies)
    try:
        if _cancelled():
            raise CopyCancelled(f"copy for {dep_id} cancelled")
        # The record says what it is waiting for: it is ``pulling`` whether an
        # image or a model is on its way, and this is how the two are told apart.
        state._update_record(dep_id, only_if=_in_flight, status="pulling", copying=note)
        by_repo: dict[str, list[Copy]] = {}
        for item in copies:
            by_repo.setdefault(item.repo, []).append(item)
        for repo, items in by_repo.items():
            _copy_repo(dep_id, repo, items, warnings, _cancelled)
            if deposed:
                raise deposed[0]
            if _cancelled():
                raise CopyCancelled(f"copy of {repo} for {dep_id} cancelled")
    finally:
        done.set()
        _unregister(dep_id, flag)
        if not deposed:
            try:
                # Whatever the record has become (a stop settles it while
                # the transfer runs), but only this step's own note.
                state._update_record(
                    dep_id, only_if=lambda r: r.get("copying") == note, copying=None
                )
            except NotLeader:
                raise
            except Exception as exc:  # noqa: BLE001 — a note, not the outcome
                logger.debug("could not clear the copy note on %s: %s", dep_id, exc)


def _copy_repo(
    dep_id: str,
    repo: str,
    items: list[Copy],
    warnings: list[str],
    cancelled: Callable[[], bool],
) -> None:
    nodes = [c.node for c in items]
    lock = _repo_lock(repo)
    while not lock.acquire(timeout=LOCK_POLL_SECONDS):
        if cancelled():
            raise CopyCancelled(f"copy of {repo} for {dep_id} cancelled")
    try:
        for item in items:
            state.publish_event(
                EventType.MODEL_REPLICATION_STARTED,
                dep_id,
                f"copying {repo} to {item.node} ({_size(item.bytes_expected)})",
                {
                    "model": repo,
                    "node": item.node,
                    "bytes_total": item.bytes_expected,
                },
            )
        started = time.monotonic()
        try:
            result = tools.models.replicate_to_nodes(repo, nodes)
        except NotLeader:
            raise
        except Exception as exc:  # noqa: BLE001 — every way a copy cannot start
            message = f"could not copy {repo} to {', '.join(nodes)}: {exc}"
            for item in items:
                state.publish_event(
                    EventType.MODEL_REPLICATION_FAILED,
                    dep_id,
                    message,
                    {"model": repo, "node": item.node, "error": str(exc)},
                )
            raise NativeRuntimeError(message) from exc
    finally:
        lock.release()

    took = round(time.monotonic() - started, 2)
    rows = {str(r.get("node") or ""): r for r in result.get("results") or []}
    failures: list[str] = []
    for item in items:
        row = rows.get(item.node) or {}
        moved = int(row.get("bytes_done") or 0)
        if row.get("ok"):
            how = "already there" if row.get("skipped") else _size(moved)
            state.publish_event(
                EventType.MODEL_REPLICATION_VERIFIED,
                dep_id,
                f"copied {repo} to {item.node} ({how})",
                {
                    "model": repo,
                    "node": item.node,
                    "bytes_done": moved,
                    "bytes_total": int(row.get("bytes_total") or item.bytes_expected),
                    "skipped": bool(row.get("skipped")),
                    "transfer_via": str(row.get("transfer_via") or ""),
                    "duration_s": row.get("duration_s", took),
                },
            )
            continue
        error = str(
            row.get("error") or row.get("reason") or "the copy did not report this node"
        )
        failures.append(f"could not copy {repo} to {item.node}: {error}")
        state.publish_event(
            EventType.MODEL_REPLICATION_FAILED,
            dep_id,
            failures[-1],
            {
                "model": repo,
                "node": item.node,
                "error": error,
                "bytes_done": moved,
                "bytes_total": int(row.get("bytes_total") or item.bytes_expected),
            },
        )
    for note in result.get("warnings") or []:
        if note not in warnings:
            warnings.append(str(note))
    if failures:
        raise NativeRuntimeError("; ".join(failures))
