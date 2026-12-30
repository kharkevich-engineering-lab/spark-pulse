"""The deployment API's one entry point, over a run backend.

This module is what the routers, the MCP tools, the reconciler and startup
recovery call. It asks :func:`tools.backends.backend_for` which backend owns a
run — Docker on every node through that node's agent, the only one today —
and calls the :class:`~spark_pulse.tools.backends.RunBackend` protocol on it.
All it adds is adaptation: a plan comes back as a dict, a status read is a
live one rather than the stored row. Nothing here branches on a record's
``runtime`` field — that field is a note about how a run was made, not a
choice about where to send it.
"""

from __future__ import annotations

import copy
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import Any, Iterator

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.tools import node_choice, recipe_fit, runtime_errors
from spark_pulse.tools.runtime_errors import NativeRuntimeError

#: The backend every run was started on before records said which.
LEGACY_BACKEND = "docker"


def _with_serves(record: dict[str, Any]) -> dict[str, Any]:
    """The record as served, with ``serves``, ``backend``, ``sync`` and ``phase`` always said.

    A record written before ``serves`` existed — or adopted from a container
    nobody recorded — was started as chat, since nothing else could be; one
    written before ``backend`` existed ran on Docker, since nothing else
    could, and has no intent to hash, so ``intent_hash`` reads ``None`` rather
    than a hash it never had. Filled in on the way out rather than written
    back: the row stays what was stored.
    """
    filled = dict(record)
    # What a resumed wait reads back (the artifact, the narrowing patterns, the
    # run's own timeout) is the backend's, not part of what a run says of itself.
    filled.pop("resume", None)
    if not filled.get("serves"):
        filled["serves"] = tools.recipe_schema.serves_of(record)
    if not filled.get("backend"):
        filled["backend"] = LEGACY_BACKEND
    filled.setdefault("intent", None)
    filled.setdefault("intent_hash", None)
    # A healthy run was written without a `sync`, so it read null: "nothing in
    # flight" is a value, and a page should not have to know that absent means
    # settled. `liveness_checked_at` is when the liveness loop last looked at
    # the run, so a loop that has stalled is visible as a stale time.
    filled["sync"] = tools.reconciler.sync_state(record)
    filled["liveness_checked_at"] = tools.reconciler.liveness_checked_at(
        str(record.get("id") or "")
    )
    # The one state a page renders (#205), derived from the fields the record
    # keeps apart. Always recomputed: a stored `phase` would be a second copy
    # of `status`/`sync` that could disagree with them.
    filled.update(tools.run_state.phase_fields(filled))
    return filled


def _backend(deployment_id: str) -> Any:
    """The backend that owns a run, chosen from its record when there is one."""
    return tools.backends.backend_for(
        tools.deployment_records.get(deployment_id) or deployment_id
    )


def list_deployments() -> list[dict[str, Any]]:
    """Every deployment, reconciled against what the nodes are running."""
    return sorted(
        (_with_serves(d) for d in tools.backends.backend_for().list_runs()),
        key=lambda d: str(d.get("created_at") or ""),
    )


#: How long one node may take to be read for an automatic choice. A node that
#: has not answered by then is unreadable for this choice, and the work asked
#: of its agent ends with the deadline.
CANDIDATE_DEADLINE_SECONDS = 20.0

#: A preview's answer is shared with the next identical ask for this long, so a
#: form asking on every keystroke costs one read. A create never takes it.
REUSE_SECONDS = 3.0

#: How long a finished claim is remembered: the run's record is in what the
#: next read sees long before this.
CLAIM_KEEP_SECONDS = 120.0

#: Held only while a choice is checked against the claims made since it was
#: read, and the claim is written: never across a call to a node.
_placing = threading.Lock()

#: The memory automatic creates have claimed on a node and not yet written to
#: a record the next read would see: ``{node_id, bytes, added_at, done_at}``.
_claims: list[dict[str, Any]] = []

_shared: dict[Any, tuple[float, Future]] = {}
_shared_lock = threading.Lock()


def forget_placements() -> None:
    """Drop the shared previews and the claims: after a create, whose run the
    next read must see, and between tests."""
    with _shared_lock:
        _shared.clear()
    with _placing:
        _claims.clear()


def _prune_claims(now: float) -> None:
    _claims[:] = [
        c
        for c in _claims
        if c["done_at"] is None or now - c["done_at"] < CLAIM_KEEP_SECONDS
    ]


def _recheck(placement: dict[str, Any]) -> dict[str, Any]:
    """The choice, checked against the claims made since it was read.

    Data only: the figures the choice was made on, less what automatic creates
    have claimed on a node since (those still starting, and those that finished
    after the read began). Chosen again when the answer no longer fits; kept
    when nothing fits any more, since the create's own memory gate judges that
    with fresh readings.
    """
    now = time.time()
    _prune_claims(now)
    since = float(placement.get("resolved_at") or 0)
    taken: dict[str, int] = {}
    for claim in _claims:
        if claim["done_at"] is None or claim["done_at"] >= since:
            taken[claim["node_id"]] = taken.get(claim["node_id"], 0) + claim["bytes"]
    if not taken:
        return placement
    candidates = [node_choice.Candidate(**c) for c in placement["candidates"]]
    adjusted = node_choice.without_claims(candidates, taken)
    prefer = [c.id for c in candidates if c.address in placement["nodes"]]
    try:
        picked, warnings = node_choice.choose(adjusted, 1, prefer)
    except ValueError:
        return placement
    if [c.address for c in picked] == placement["nodes"]:
        return placement
    ranked = node_choice.rank(adjusted, prefer)
    again = dict(placement)
    again.update(
        nodes=[c.address for c in picked],
        labels=[c.label for c in picked],
        reason=node_choice.reason_for(picked[0], ranked)
        + "; chosen again at create, because another run was just placed",
        warnings=warnings,
        candidates=[c.to_dict() for c in ranked],
    )
    return again


@contextmanager
def claimed(placement: dict[str, Any] | None) -> Iterator[dict[str, Any] | None]:
    """Hold a node's share of memory while a run is created on it.

    Under one short lock the choice is checked against the claims made since it
    was read (:func:`_recheck`) and this run's claim is written; the lock is
    released before the pre-flight and the create call any node. A second
    create therefore sees this one's claim, and a named create, which claims
    nothing, never waits for an automatic one.
    """
    if placement is None or not placement.get("automatic") or placement.get("spread"):
        yield placement
        return
    with _placing:
        placement = _recheck(placement)
        chosen = next(
            (c for c in placement["candidates"] if c["address"] in placement["nodes"]),
            None,
        )
        entry = {
            "node_id": (chosen or {}).get("id", ""),
            "bytes": int((chosen or {}).get("claim_bytes") or 0),
            "added_at": time.time(),
            "done_at": None,
        }
        _claims.append(entry)
    try:
        yield placement
    finally:
        entry["done_at"] = time.time()


def _control_record() -> Any | None:
    try:
        # registry-all: the control node is found whatever its admission state
        return next(
            (n for n in tools.node_registry.list_nodes() if n.is_control_plane), None
        )
    except Exception:  # noqa: BLE001 - an unreadable registry names no control node
        return None


def normalize_nodes(nodes: list[str] | None) -> list[str] | None:
    """A lone named control node is the unnamed solo run it always was.

    It plans on 127.0.0.1 with no multi-node warning, not as a cluster of one
    on the machine's LAN address. Left alone when this machine may not run
    anything (control-only, not schedulable, a Mac): the planner refuses it
    with its reason.
    """
    named = [str(n) for n in (nodes or []) if str(n).strip()]
    if len(named) != 1:
        return named or None
    control = _control_record()
    if (
        control is None
        or not config.control_agent_enabled
        or not control.schedulable
        or tools.node_facts.is_mac(control.id)
    ):
        return named
    address = named[0]
    if address == control.address or address in control.fabric_addresses:
        return None
    try:
        if tools.node_service.is_local_address(address):
            return None
    except Exception:  # noqa: BLE001 - best effort; the address still names it
        pass
    return named


def _candidate_for(
    record: Any, ask: dict[str, Any], deadline: float | None = None
) -> node_choice.Candidate | None:
    """One node as the pre-flight sees this run on it; ``None`` when the
    recipe cannot run there at all (a platform, an engine, a constraint)."""
    is_control = bool(record.is_control_plane)
    candidate = node_choice.Candidate(
        id=record.id,
        label=record.label,
        address=record.address,
        is_control=is_control,
    )
    nodes = None if is_control else [record.address]
    try:
        plan = _plan_named(nodes=nodes, **ask)
    except runtime_errors.MemoryFitError as exc:
        candidate.fits = False
        candidate.memory_ok = False
        candidate.why_not = exc.reason
        return candidate
    except NativeRuntimeError:
        return None
    try:
        report = tools.preflight.run(plan=plan, deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - a node that cannot be asked
        candidate.readable = False
        candidate.why_not = str(exc)[:200] or type(exc).__name__
        return candidate
    entry = next(iter(plan.get("memory_budget") or []), None) or {}
    _read_into(candidate, entry, report.get("checks") or [])
    if not report.get("can_proceed", True) and candidate.fits:
        candidate.fits = False
    if not candidate.fits and not candidate.why_not:
        candidate.why_not = str(report.get("summary") or "")
    candidate.ready = report.get("verdict") == tools.preflight.VERDICT_READY
    return candidate


def _read_into(
    candidate: node_choice.Candidate,
    entry: dict[str, Any],
    checks: list[dict[str, Any]],
) -> None:
    """Fill ``candidate`` from its node's memory budget and its checks."""
    left = entry.get("left_bytes")
    claim = entry.get("claim_bytes")
    candidate.free_bytes = entry.get("free_bytes")
    candidate.holders = [
        str(h.get("name") or h.get("id")) for h in entry.get("holders") or []
    ]
    candidate.claim_bytes = int(claim or 0)
    candidate.claim_source = str(entry.get("claim_source") or "")
    candidate.total_bytes = entry.get("total_bytes")
    if left is not None:
        candidate.room_bytes = int(left)
        candidate.left_bytes = int(left) - int(claim or 0)
    for check in checks:
        if check.get("id") == tools.preflight.CHECK_REACHABILITY and (
            check.get("status") == tools.preflight.STATUS_FAIL
        ):
            candidate.readable = False
            candidate.why_not = str(check.get("observed") or "")
    if candidate.readable and entry and entry.get("total_bytes") is None:
        # An agent that gave no memory figure leaves the node unread, not full.
        candidate.readable = False
        candidate.why_not = str(entry.get("reason") or "it reported no memory")
    if entry.get("fits") is False:
        candidate.memory_ok = False
        candidate.fits = False
    candidate.broken_memory = any(
        check.get("id") == tools.preflight.CHECK_MEMORY_SHAPE
        and (check.get("detail") or {}).get("no_unbroken_block")
        for check in checks
    )


def _candidates_together(
    records: list[Any], ask: dict[str, Any], deadline: float
) -> list[node_choice.Candidate]:
    """``records`` as the pre-flight sees this run spread over all of them."""
    out = [
        node_choice.Candidate(
            id=r.id, label=r.label, address=r.address, is_control=r.is_control_plane
        )
        for r in records
    ]
    try:
        plan = _plan_named(nodes=[r.address for r in records], **ask)
        report = tools.preflight.run(plan=plan, deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - what these nodes say is unknown
        for candidate in out:
            candidate.readable = False
            candidate.why_not = str(exc)[:200] or type(exc).__name__
        return out
    entries = {str(e.get("key") or ""): e for e in plan.get("memory_budget") or []}
    for candidate in out:
        key = "" if candidate.is_control else candidate.address
        checks = [
            c
            for c in report.get("checks") or []
            if c.get("node_id") == candidate.id
            # Said of the whole run, on whichever node comes first.
            and c.get("id") != tools.preflight.CHECK_SPLIT
        ]
        _read_into(candidate, entries.get(key) or {}, checks)
        failed = [c for c in checks if c.get("status") == tools.preflight.STATUS_FAIL]
        if failed:
            candidate.fits = False
            candidate.why_not = candidate.why_not or str(failed[0].get("observed"))
        candidate.ready = not any(c.get("costs_time") for c in checks)
    return out


def _same_platform(pool: list[Any], spread: int) -> list[Any]:
    """The nodes one run can span: one engine image runs on every rank, so
    they are of one platform. The control node's when it has enough nodes,
    else the largest; every node when the platforms are not known."""
    groups: dict[str, list[Any]] = {}
    for node in pool:
        groups.setdefault(tools.node_facts.platform_of(node.id), []).append(node)
    enough = [g for g in groups.values() if len(g) >= spread]
    if not enough:
        return pool
    return min(enough, key=lambda g: (not any(n.is_control_plane for n in g), -len(g)))


def _spread_over(
    recipe_id: str,
    pool: list[Any],
    ask: dict[str, Any],
    spread: int,
    skip_memory_fit: bool,
    started: float,
    why: str = "the shape spans",
) -> dict[str, Any] | None:
    """The ``spread`` nodes with room for this run, the control node leading
    when it is one of them. Nodes with their fabric ports recorded come before
    those without: the ranks talk to each other over them."""
    pool = _same_platform(
        sorted(pool, key=lambda n: (not n.is_control_plane, n.id)), spread
    )
    if len(pool) < spread:
        return None
    # The run is planned as it would be, over groups that cover every node.
    groups = [pool[i : i + spread] for i in range(0, len(pool) - spread + 1, spread)]
    if len(pool) % spread:
        groups.append(pool[-spread:])
    deadline = time.monotonic() + float(CANDIDATE_DEADLINE_SECONDS)
    found: dict[str, node_choice.Candidate] = {}
    with ThreadPoolExecutor(max_workers=len(groups)) as workers:
        for answers in workers.map(
            lambda group: _candidates_together(group, ask, deadline), groups
        ):
            for candidate in answers:
                known = found.get(candidate.id)
                if known is None or not known.readable:
                    found[candidate.id] = candidate
    candidates = list(found.values())
    wired = {n.id for n in pool if n.infiniband_interfaces}
    good = [c for c in candidates if c.readable and c.fits and c.id in wired]
    warnings: list[str] = []
    try:
        picked, warnings = node_choice.choose(
            good if len(good) >= spread else candidates, spread
        )
    except ValueError as exc:
        if not skip_memory_fit:
            raise runtime_errors.MemoryFitError(recipe_id, str(exc)) from exc
        picked = node_choice.rank(candidates)[:spread]
        picked.sort(key=lambda c: (not c.is_control, c.id))
        warnings = ["not every node has room; the memory fit was skipped"]
    by_id = {n.id: n for n in pool}
    chosen = [by_id[c.id] for c in picked]
    return {
        "automatic": True,
        "spread": True,
        "nodes": [n.address for n in chosen],
        "labels": [n.label for n in chosen],
        "reason": f"{', '.join(n.label for n in chosen)}: {why} {spread} nodes",
        "warnings": warnings,
        "candidates": [c.to_dict() for c in node_choice.rank(candidates)],
        "resolved_at": started,
    }


def resolve_placement(
    recipe_id: str,
    *,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    nodes: list[str] | None = None,
    skip_memory_fit: bool = False,
    automatic: bool = False,
    spread: int = 1,
    cached: bool = False,
) -> dict[str, Any] | None:
    """Where a run that names no node goes, by the one rule in :mod:`node_choice`.

    ``None`` when the caller named nodes, or only one node could take the run
    (a one-machine install is unchanged), or the run's shape occupies several
    nodes and nobody asked to spread it: a caller that names none gets this
    machine there, never a spread. A recipe whose constraints say how many
    nodes it needs is given that many. Otherwise the answer: the nodes to
    send (a lone control node as the control node's own address, which the
    planner reads as the unnamed solo run), the reason in one line, any
    warning, and every candidate's figures. Raises :class:`NativeRuntimeError`
    when it fits nowhere, with each node's figure.

    ``automatic`` says the nodes in ``nodes`` are only what a form showed: the
    choice is made again, and a node that differs from the one shown goes in
    the reason. ``spread`` above one is the form asking, explicitly, for that
    many nodes, because the shape it shows needs them (:func:`_spread_over`).
    ``cached`` shares one read among identical asks a few seconds apart; a
    create never sets it.
    """
    if nodes and not automatic:
        return None
    shown = [str(n) for n in (nodes or [])] if automatic else []
    if len(shown) > 1:
        return None
    if cached and not shown:
        ask_key = (
            _key(recipe_id, engine, variant, model, params, extra_args, spread),
            bool(skip_memory_fit),
        )
        return copy.deepcopy(
            _share(
                ask_key,
                lambda: _resolve(
                    recipe_id,
                    engine,
                    variant,
                    model,
                    params,
                    extra_args,
                    skip_memory_fit,
                    shown,
                    spread,
                ),
            )
        )
    return _resolve(
        recipe_id,
        engine,
        variant,
        model,
        params,
        extra_args,
        skip_memory_fit,
        shown,
        spread,
    )


def _key(*parts: Any) -> str:
    import json

    return json.dumps(parts, sort_keys=True, default=str)


def _share(key: Any, compute: Any) -> Any:
    """One read per identical ask while one is in flight or a few seconds old."""
    with _shared_lock:
        now = time.monotonic()
        entry = _shared.get(key)
        if entry is not None and (
            not entry[1].done() or now - entry[0] < REUSE_SECONDS
        ):
            future = entry[1]
            mine = False
        else:
            future = Future()
            _shared[key] = (now, future)
            mine = True
            for stale in [
                k for k, (t, f) in _shared.items() if f.done() and now - t > 60
            ]:
                del _shared[stale]
    if mine:
        try:
            future.set_result(compute())
        except BaseException as exc:  # noqa: BLE001 - handed to every waiter
            with _shared_lock:
                _shared.pop(key, None)
            future.set_exception(exc)
    return future.result()


def _unread(record: Any, why: str) -> node_choice.Candidate:
    return node_choice.Candidate(
        id=record.id,
        label=record.label,
        address=record.address,
        is_control=bool(record.is_control_plane),
        readable=False,
        why_not=why,
    )


def _resolve(
    recipe_id: str,
    engine: str | None,
    variant: str | None,
    model: str | None,
    params: dict[str, Any] | None,
    extra_args: list[str] | None,
    skip_memory_fit: bool,
    shown: list[str],
    spread: int,
) -> dict[str, Any] | None:
    started = time.time()
    recipe = tools.recipes.get_recipe(recipe_id)
    if recipe is None:
        return None
    try:
        records = list(tools.node_registry.list_nodes())
        pool = [
            n
            for n in tools.node_facts.without_macs(
                tools.node_registry.schedulable_of(records)
            )
            if n.address
        ]
    except Exception:  # noqa: BLE001 - the planner reports an unreadable registry
        return None
    if len(pool) < 2:
        return None
    warnings: list[str] = []
    # A recipe that says how many nodes it needs (`cluster_only`, `min_nodes`)
    # has asked for them itself: Automatic then chooses that many, where it
    # used to give up and leave the run to be refused for naming one node. A
    # shape is different and is still never spread unasked: `tensor_parallel:
    # 2` may be one machine with two GPUs.
    needed = recipe_fit.nodes_needed(recipe)
    by_recipe = spread <= 1 and needed > 1
    if by_recipe:
        spread = needed
    ask: dict[str, Any] = {
        "recipe_id": recipe_id,
        "engine": engine,
        "variant": variant,
        "model": model,
        "params": params or {},
        "extra_args": extra_args or [],
        "allow_missing_model": True,
        "skip_memory_fit": skip_memory_fit,
    }
    if spread > 1:
        return _spread_over(
            recipe_id,
            pool,
            ask,
            spread,
            skip_memory_fit,
            started,
            why="the recipe needs" if by_recipe else "the shape spans",
        )
    limit = float(CANDIDATE_DEADLINE_SECONDS)
    deadline = time.monotonic() + limit
    workers = ThreadPoolExecutor(max_workers=len(pool))
    futures = {
        workers.submit(_candidate_for, record, ask, deadline): record for record in pool
    }
    done, pending = wait(futures, timeout=limit)
    # A node still at it is unreadable for this choice; its work ends with the
    # deadline it was given, and nothing here waits for it.
    workers.shutdown(wait=False, cancel_futures=True)
    candidates = []
    plain_error: Exception | None = None
    for future, record in futures.items():
        if future in pending:
            candidates.append(_unread(record, f"no answer within {limit:g}s"))
            continue
        try:
            found = future.result()
        except NativeRuntimeError as exc:
            plain_error = plain_error or exc
            continue
        except Exception as exc:  # noqa: BLE001 - one node's failure is its own
            candidates.append(_unread(record, str(exc)[:200] or type(exc).__name__))
            continue
        if found is not None:
            candidates.append(found)
    if not candidates:
        # The recipe runs nowhere here: the plain planner says why.
        _plan_named(nodes=None, **ask)
        return None
    # Nodes of one size are judged on one claim: a measurement only some of
    # them found (it was filed under a name one candidate shares) counts for
    # all of that size, before anything is chosen.
    candidates = node_choice.harmonise_claims(candidates, tools.footprints.size_key)
    by_id = {n.id: n for n in pool}
    prefer = [n.id for n in pool if n.address in shown]
    try:
        picked, warnings = node_choice.choose(candidates, 1, prefer)
    except ValueError as exc:
        # Memory, and the caller may go past it: the same refusal a single node
        # gives, with every node's figure, unless the caller said to start
        # anyway (``skip_memory_fit``): then the best node by the rule is used
        # and the warning says it does not fit.
        readable = [c for c in node_choice.rank(candidates, prefer) if c.readable]
        if not (skip_memory_fit and readable):
            raise runtime_errors.MemoryFitError(recipe_id, str(exc)) from exc
        picked = readable[:1]
        warnings = [
            f"{picked[0].label} has no room for this run; it is used because "
            "the memory fit was skipped"
        ]
    ranked = node_choice.rank(candidates, prefer)
    chosen_nodes = [by_id[c.id] for c in picked]
    reason = node_choice.reason_for(picked[0], ranked)
    addresses = [n.address for n in chosen_nodes]
    if shown and addresses != shown:
        was = next((n.label for n in pool if n.address in shown), shown[0])
        reason += f"; the form showed {was}, chosen again at create"
    return {
        "automatic": True,
        "nodes": addresses,
        "labels": [n.label for n in chosen_nodes],
        "reason": reason,
        "warnings": warnings,
        "candidates": [c.to_dict() for c in ranked],
        "resolved_at": started,
    }


def _placement_note(placement: dict[str, Any]) -> dict[str, Any]:
    """What the run's record keeps of how its node was chosen."""
    return {
        "automatic": True,
        "nodes": placement["labels"],
        "reason": placement["reason"],
        "warnings": placement["warnings"],
    }


def create_deployment(
    recipe_id: str,
    name: str,
    params: dict[str, Any],
    nodes: list[str] | None = None,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    extra_args: list[str] | None = None,
    allow_missing_model: bool = False,
    skip_memory_fit: bool = False,
    placement: dict[str, Any] | None = None,
    automatic: bool = False,
) -> dict[str, Any]:
    """Start a deployment on the backend that owns the request.

    ``params`` is what the caller actually asked for, not the recipe's defaults
    merged in: the native path needs to tell an explicit setting apart from a
    default when it decides what to refuse and how to explain it.

    A request that names no node is placed here, once, and the node is on the
    run's record with the reason. A caller that already resolved and claimed
    (the router, which showed it to the pre-flight) hands the answer in.
    """
    if placement is None:
        placement = resolve_placement(
            recipe_id,
            engine=engine,
            variant=variant,
            model=model,
            params=params,
            extra_args=extra_args,
            nodes=nodes,
            skip_memory_fit=skip_memory_fit,
            automatic=automatic,
        )
        with claimed(placement) as placement:
            return _start(
                recipe_id,
                name,
                params,
                placement["nodes"] if placement is not None else nodes,
                engine,
                variant,
                model,
                extra_args,
                allow_missing_model,
                skip_memory_fit,
                placement,
            )
    return _start(
        recipe_id,
        name,
        params,
        nodes,
        engine,
        variant,
        model,
        extra_args,
        allow_missing_model,
        skip_memory_fit,
        placement,
    )


def _start(
    recipe_id: str,
    name: str,
    params: dict[str, Any],
    nodes: list[str] | None,
    engine: str | None,
    variant: str | None,
    model: str | None,
    extra_args: list[str] | None,
    allow_missing_model: bool,
    skip_memory_fit: bool,
    placement: dict[str, Any] | None,
) -> dict[str, Any]:
    with _shared_lock:
        _shared.clear()
    note = _placement_note(placement) if placement is not None else None
    started = tools.backends.backend_for(params).start(
        recipe_id,
        name,
        params,
        nodes=normalize_nodes(nodes),
        engine=engine,
        variant=variant,
        model=model,
        extra_args=extra_args,
        allow_missing_model=allow_missing_model,
        skip_memory_fit=skip_memory_fit,
        placement=note,
    )
    if isinstance(started, dict):
        started = {k: v for k, v in started.items() if k != "resume"}
    return started


def _plan_named(
    recipe_id: str,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    nodes: list[str] | None = None,
    allow_missing_model: bool = True,
    skip_memory_fit: bool = False,
) -> dict[str, Any]:
    """The plan for the nodes as named (none: this machine), never placed."""
    nodes = normalize_nodes(nodes)
    return (
        tools.backends.backend_for(params)
        .plan(
            recipe_id,
            engine=engine,
            variant=variant,
            model=model,
            params=params or {},
            extra_args=extra_args or [],
            nodes=nodes,
            solo=not nodes,
            allow_missing_model=allow_missing_model,
            skip_memory_fit=skip_memory_fit,
        )
        .to_dict()
    )


def plan_deployment(
    recipe_id: str,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    nodes: list[str] | None = None,
    allow_missing_model: bool = True,
    skip_memory_fit: bool = False,
    automatic: bool = False,
    cached: bool = False,
) -> dict[str, Any]:
    """Dry run: resolve everything a create would, start nothing.

    With no node named the answer carries ``placement``: where the run would
    go and why, which the form shows and then sends back as the node.
    """
    placement = resolve_placement(
        recipe_id,
        engine=engine,
        variant=variant,
        model=model,
        params=params,
        extra_args=extra_args,
        nodes=nodes,
        skip_memory_fit=skip_memory_fit,
        automatic=automatic,
        cached=cached,
    )
    plan = _plan_named(
        recipe_id,
        engine=engine,
        variant=variant,
        model=model,
        params=params,
        extra_args=extra_args,
        nodes=placement["nodes"] if placement is not None else nodes,
        allow_missing_model=allow_missing_model,
        skip_memory_fit=skip_memory_fit,
    )
    if placement is not None:
        plan["placement"] = placement
    return plan


def check_liveness(deployment_id: str) -> dict[str, Any]:
    """Ask the run's backend whether its engine is still there (#354)."""
    return _backend(deployment_id).check_liveness(deployment_id)


def guard_stopped(
    deployment_id: str, message: str, killed: bool = False, container: str = ""
) -> dict[str, Any]:
    """A node's memory guard stopped one of this run's containers: settle the
    run, through its backend, as ``error`` with ``message``. ``container`` is
    the name of the container the guard stopped; a run whose current containers
    do not include it was replaced since, and is left alone."""
    return _backend(deployment_id).guard_stopped(
        deployment_id, message, killed, container
    )


def stop_deployment(deployment_id: str) -> dict[str, Any] | None:
    return _backend(deployment_id).stop(deployment_id)


def delete_deployment(deployment_id: str) -> bool:
    return _backend(deployment_id).delete(deployment_id)


def get_logs(deployment_id: str, lines: int = 200) -> str:
    return _backend(deployment_id).logs(deployment_id, lines)


def get_deployment(deployment_id: str) -> dict[str, Any] | None:
    """One deployment, with the status the nodes report rather than the row."""
    record = tools.deployment_records.get(deployment_id)
    if record is None:
        return None
    live = tools.backends.backend_for(record).status(deployment_id)
    return _with_serves(live) if live is not None else None
