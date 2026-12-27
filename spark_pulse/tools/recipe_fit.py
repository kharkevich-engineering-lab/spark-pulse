"""Whether a recipe can run on the fleet this control plane has (#172).

An x86_64 workstation was offered every recipe in the catalogue, and the first
one it deployed downloaded its model and then failed at the pull: the engine
image had no amd64 build. The answer was knowable before anything moved — the
node says which platform it is (``NodeFacts.platform``) and the engine index
says which platforms each image carries (``arch``) — so it is asked here, once
per recipe, and the Recipes page, the deploy dialog and the plan all read the
same answer.

The verdict is one of three:

* ``runs`` — some engine the recipe supports, enabled and published, has a
  variant whose image covers enough of the fleet's nodes;
* ``unknown`` — it would, but only by counting a node whose platform is not
  known (an agent too old to report it, or one not connected). Unknown is not
  a mismatch: the page shows such a recipe as runnable and says nothing;
* ``wont_run`` — with the first reason, in the order an operator can act on:
  too few nodes, no engine that supports it, no image for the fleet's
  platforms.

* ``tight`` — it runs, but its weights and the engine's overhead come within
  10% of a node's memory (#173). A recipe that states what a run takes
  (``memory_gib``) is held to that figure instead of the estimate.

Memory is the last input (#173): a recipe that runs by platform is held
against each node's memory — VRAM on a discrete card, the unified pool less
the host reserve on a Spark (#171) — and needing more than the node has is a
``wont_run`` that says by how much. Both halves are gathered in the
background and cached, so a listing never waits on a node or on the hub; a
figure not gathered yet leaves the verdict as the platforms made it.

Pure apart from :func:`fleet`, which reads the registry and the agents' last
heartbeat; :func:`fit` takes both as arguments so it is tested with neither.
"""

from __future__ import annotations

import json
import logging
import math
import re
import shlex
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

logger = logging.getLogger(__name__)

RUNS = "runs"
UNKNOWN = "unknown"
WONT_RUN = "wont_run"
TIGHT = "tight"

#: A need within this share of a node's memory is ``tight``.
TIGHT_MARGIN = 0.9

#: What an engine holds beyond the weights before it serves a token — the
#: CUDA context, the allocator, activations. The same figure ``vram`` uses.
RUNTIME_OVERHEAD_BYTES = 2 * 1024**3

#: How long a node's memory or a model's weight size is trusted before it is
#: gathered again. Neither changes between two page loads.
CACHE_SECONDS = 300.0


@dataclass(frozen=True)
class FleetNode:
    """One node a run could use: its id, name and platform (empty: unknown)."""

    id: str
    name: str
    platform: str = ""
    #: What a run can have of the node's memory (#171): a discrete card's
    #: VRAM, or a unified pool less the host reserve. None is unknown.
    memory_bytes: int | None = None


@dataclass(frozen=True)
class Variant:
    """One engine variant as far as fitting is concerned: ``arch`` is every
    platform it has a build for, as an image or as a download."""

    engine: str
    variant: str
    arch: tuple[str, ...]
    usable: bool = True


@dataclass
class Fit:
    verdict: str
    reason: str = ""
    #: engine -> the variants that run on the fleet (empty: none do).
    engines: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict, "reason": self.reason, "engines": self.engines}


def nodes_needed(recipe: dict[str, Any]) -> int:
    """How many nodes the recipe's constraints ask for."""
    needed = max(1, int(recipe.get("min_nodes") or 1))
    if recipe.get("cluster_only"):
        needed = max(needed, 2)
    return needed


def _platforms_phrase(nodes: Iterable[FleetNode]) -> str:
    names = sorted({n.platform.removeprefix("linux/") for n in nodes if n.platform})
    return " or ".join(names)


def _gb(value: float) -> str:
    return f"{value / 1e9:.0f} GB" if value >= 10e9 else f"{value / 1e9:.1f} GB"


def memory_fit(
    need_bytes: int | None, fleet_nodes: list[FleetNode], needed: int = 1
) -> Fit | None:
    """``wont_run`` or ``tight`` by memory, or None when it fits or is unknown.

    ``need_bytes`` is the recipe's weights plus the engine's overhead, split
    evenly over the ``needed`` nodes a cluster recipe spans. The nodes it
    would take are the ones with the most memory, and the smallest of those
    is the one that decides. A node whose memory is not known yet, or a need
    nobody could size, is not a verdict. Pure.
    """
    if not need_bytes:
        return None
    sized = sorted(
        (n for n in fleet_nodes if n.memory_bytes),
        key=lambda n: n.memory_bytes or 0,
        reverse=True,
    )
    if len(sized) < needed:
        return None
    weakest = sized[needed - 1]
    have = int(weakest.memory_bytes or 0)
    per_node = math.ceil(need_bytes / needed)
    mac = weakest.platform.startswith("darwin/")
    where = f"{_gb(have)} on {weakest.name}"
    span = " per node" if needed > 1 else ""
    if per_node > have and mac:
        return Fit(
            WONT_RUN,
            f"too large for this Mac's GPU memory: needs ~{_gb(per_node)}, {where}",
        )
    if per_node > have:
        return Fit(WONT_RUN, f"needs ~{_gb(per_node)}{span}, {where}")
    if per_node > have * TIGHT_MARGIN:
        return Fit(TIGHT, f"needs ~{_gb(per_node)}{span} of {where}")
    return None


def fit(
    recipe: dict[str, Any],
    fleet_nodes: list[FleetNode],
    variants: list[Variant],
    need_bytes: int | None = None,
) -> Fit:
    """The verdict for one recipe on ``fleet_nodes``. Pure.

    ``recipe`` is the listing payload: ``engine_support`` says which engines
    can run it at all (and why not), ``min_nodes``/``cluster_only`` how many
    nodes it needs.
    """
    needed = nodes_needed(recipe)
    if needed > 1:
        # A run across nodes is containers on a fabric, and a Mac has neither.
        others = [n for n in fleet_nodes if not n.platform.startswith("darwin/")]
        if fleet_nodes and not others:
            return Fit(WONT_RUN, f"needs {needed} nodes that are not Macs")
        fleet_nodes = others
    if not fleet_nodes:
        return Fit(WONT_RUN, "no schedulable node")
    if len(fleet_nodes) < needed:
        return Fit(
            WONT_RUN,
            f"needs {needed} nodes, {len(fleet_nodes)} available",
        )

    support = recipe.get("engine_support") or []
    candidates = [
        s["engine"] for s in support if s.get("supported") and s.get("enabled", True)
    ]
    if not candidates:
        refused = next((s for s in support if s.get("reason")), None)
        reason = (
            f"{refused['engine']}: {refused['reason']}"
            if refused
            else "no enabled engine runs this recipe"
        )
        return Fit(WONT_RUN, reason)

    runnable: dict[str, list[str]] = {}
    by_unknown: dict[str, list[str]] = {}
    able: dict[str, FleetNode] = {}
    for engine in candidates:
        for spec in variants:
            if spec.engine != engine or not spec.usable:
                continue
            arch = set(spec.arch)
            known = [n for n in fleet_nodes if n.platform and n.platform in arch]
            unknown = [n for n in fleet_nodes if not n.platform]
            if len(known) >= needed:
                runnable.setdefault(engine, []).append(spec.variant)
                able.update((n.id, n) for n in [*known, *unknown])
            elif len(known) + len(unknown) >= needed:
                by_unknown.setdefault(engine, []).append(spec.variant)

    if runnable:
        # Only the nodes some variant has a build for: the memory of a Spark is
        # no room for an engine that only a Mac has.
        memory = memory_fit(need_bytes, list(able.values()), needed)
        if memory is not None:
            return Fit(memory.verdict, memory.reason, engines=runnable)
        return Fit(RUNS, engines=runnable)
    if by_unknown:
        return Fit(UNKNOWN, engines=by_unknown)

    platforms = _platforms_phrase(fleet_nodes)
    published = [
        e for e in candidates if any(v.engine == e and v.usable for v in variants)
    ]
    if not published:
        return Fit(WONT_RUN, f"no published image for {' or '.join(candidates)}")
    return Fit(
        WONT_RUN,
        (
            f"no {platforms} image for {' or '.join(published)}"
            if platforms
            else f"no image for {' or '.join(published)} on this fleet"
        ),
    )


# ── The fleet and the engines, as they are now ──────────────────────────────


def fleet(with_memory: bool = False) -> list[FleetNode] | None:
    """The nodes a run could use, with each one's reported platform.

    Every registered node that is schedulable and not marked ``dead`` — the
    rule the Settings cluster block uses, so the Recipes page and the cluster
    switch agree on how many nodes there are. The platform comes from the
    agent's last heartbeat; a node with no connection, or an agent older than
    the field, is unknown. ``None`` is a registry that could not be read —
    not the same as ``[]``, a fleet with no schedulable node.
    """
    from spark_pulse import tools

    try:
        # An inert control row (control-only) is no node: not counted, not
        # sized, whatever schedulable_of is later asked.
        registered = tools.node_registry.admitted_nodes()
        schedulable = tools.node_registry.schedulable_of(registered)
    except Exception:  # noqa: BLE001 — a listing must not fail on the registry
        logger.debug("node registry unreadable; the fleet is unknown")
        return None
    out: list[FleetNode] = []
    for node in schedulable:
        # As it enrolled when it is not connected: a Mac asleep is still one.
        platform = tools.node_facts.platform_of(node.id)
        out.append(
            FleetNode(
                node.id,
                node.name or node.id,
                platform,
                (
                    node_capacity(node.id, node.address, node.is_control_plane)
                    if with_memory
                    else None
                ),
            )
        )
    from spark_pulse.config import config

    if config.control_agent_enabled and not any(n.is_control_plane for n in registered):
        # The machine this runs on is always one node, whether or not the
        # registry has caught up with saying so (settings counts it the same).
        out.append(FleetNode("control", "this machine", ""))
    return out


def platforms_of(addresses: list[str], needed: int = 1) -> list[FleetNode]:
    """The nodes a plan targets, with their platforms; none named is this one.

    An empty list is a solo run on the machine this process runs on, the
    same reading the topology gives it. The planner never leaves it empty
    when the control node is not schedulable, but if it were, every
    schedulable node is returned so the platform check is never skipped.
    """
    from spark_pulse import tools

    nodes = fleet() or []
    try:
        records = tools.node_registry.admitted_nodes()
    except Exception:  # noqa: BLE001
        return []
    if not addresses:
        from spark_pulse.config import config

        if not config.control_agent_enabled:
            # Nothing runs on this machine: the planner's own default, the
            # lowest-id schedulable peers the recipe needs.
            from spark_pulse.tools import node_choice

            # The planner's own rule over the planner's own input: the
            # registry's schedulable records, never the fleet's list.
            chosen = node_choice.default_placement(
                tools.node_facts.without_macs(
                    tools.node_registry.schedulable_of(records)
                ),
                needed,
            )
            ids = {n.id for n in chosen}
            return [n for n in nodes if n.id in ids]
        control = next((n for n in records if n.is_control_plane), None)
        if control is None:
            return [n for n in nodes if n.id == "control"]
        if not control.schedulable:
            # A run is put on a Mac only by name.
            return [n for n in nodes if not n.platform.startswith("darwin/")]
        return [n for n in nodes if n.id == control.id]
    by_address = {n.address: n.id for n in records}
    ids = {by_address.get(a) for a in addresses}
    return [n for n in nodes if n.id in ids]


#: How long a plan waits for a node's memory or a model's size before it calls
#: the figure unknown. A listing never waits; a plan that may refuse a run does.
PLAN_WAIT_SECONDS = 8.0

#: What an operator sets to size a run themselves: the recipe's own figure was
#: for its own context and fraction, so it is not held against theirs.
_SIZING_PARAMS = ("gpu_memory_utilization", "gpu_mem_util", "max_model_len")
_FRACTION_FLAGS = ("--gpu-memory-utilization", "--mem-fraction-static")
_SIZING_FLAGS = (
    *_FRACTION_FLAGS,
    "--max-model-len",
    "--context-length",
    "--ctx-size",
    "-c",
)


def _operator_sizing(
    params: dict[str, Any] | None, extra_args: list[str] | None
) -> tuple[bool, float | None]:
    """Whether the caller sized the run, and the memory fraction they chose."""
    params = params or {}
    tokens = [str(t) for t in extra_args or []]
    sized = any(params.get(k) not in (None, "") for k in _SIZING_PARAMS) or any(
        t.split("=", 1)[0] in _SIZING_FLAGS for t in tokens
    )
    raw = next(
        (
            params.get(k)
            for k in ("gpu_memory_utilization", "gpu_mem_util")
            if params.get(k)
        ),
        None,
    )
    if raw is None:
        found = _flag_values(tokens, _FRACTION_FLAGS)
        raw = found[0] if found else None
    try:
        fraction = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        fraction = None
    if fraction is not None and not 0 < fraction <= 1:
        fraction = None
    return sized, fraction


#: Flags that put part of a model somewhere other than the card: layers or
#: experts kept in system memory. A run that asks for them is sized by the
#: operator on purpose, so the card's memory alone never refuses it.
_OFFLOAD_FLAGS = (
    "-ngl",
    "--n-gpu-layers",
    "--gpu-layers",
    "--n-cpu-moe",
    "-ncmoe",
    "--cpu-moe",
    "-cmoe",
    "--cpu-offload-gb",
    "--cpu-offload",
    "--offload",
)


#: Quantising while the model loads: the repository holds the bigger weights
#: and the run keeps fewer bytes than the listing says. ``--quantization`` takes
#: both the formats a checkpoint is already in (awq, gptq, modelopt, mxfp4: the
#: size is the listed one) and the ones the engine applies itself, which are
#: these.
_ONLINE_QUANTISATION = frozenset(
    {
        "fp8",
        "fbgemm_fp8",
        "w8a8_fp8",
        "int8",
        "w8a8_int8",
        "experts_int8",
        "bitsandbytes",
        "bnb",
        "torchao",
        "fp4",
    }
)
_ONLINE_QUANTISATION_FLAGS = ("--load-in-4bit", "--load-in-8bit", "--torchao-config")


def _arguments(recipe: dict[str, Any], extra_args: list[str] | None) -> list[str]:
    tokens = [str(t) for t in extra_args or []]
    try:
        tokens += _args_tokens(recipe)
    except Exception:  # noqa: BLE001 — a recipe that cannot be read says nothing
        pass
    return tokens


def _offloads(recipe: dict[str, Any], extra_args: list[str] | None) -> bool:
    return any(
        t.split("=", 1)[0] in _OFFLOAD_FLAGS for t in _arguments(recipe, extra_args)
    )


def _quantises_online(recipe: dict[str, Any], extra_args: list[str] | None) -> bool:
    tokens = _arguments(recipe, extra_args)
    if any(t.split("=", 1)[0] in _ONLINE_QUANTISATION_FLAGS for t in tokens):
        return True
    named = _flag_values(tokens, ("--quantization", "-q", "--quantize"))
    named += _flag_values(tokens, ("--load-format",))
    return any(v.strip().lower() in _ONLINE_QUANTISATION for v in named)


@dataclass(frozen=True)
class MemoryCheck:
    """What the nodes' memory says of a run: ``refuse`` stops it, ``warn`` does not."""

    refuse: str = ""
    warn: str = ""


def memory_check(
    recipe: dict[str, Any],
    addresses: list[str],
    *,
    spread: int = 1,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    wait: float = PLAN_WAIT_SECONDS,
) -> MemoryCheck:
    """Whether a run fits the nodes it will take, judged only as far as it is known.

    ``spread`` is how many nodes the model is split over: the ranks of the run
    (one GPU a node), not what the recipe asks of a cluster. A run is refused
    only when the weights alone are more than a node has: the weights are
    exact (the files the engine loads, from the hub's listing) or the recipe
    states what a run takes. Weights plus the engine's overhead over what a
    node has is a warning, because the overhead and the cache are estimates.
    Nothing is refused for a figure that could not be had, for a run that
    offloads to system memory, or for a context or fraction the caller chose
    that the recipe's own figure was not made for. Discrete cards are judged by
    their VRAM and a Spark by its unified pool less the host reserve, as the
    listing does.
    """
    from spark_pulse import tools

    spread = max(1, spread)
    try:
        targets = platforms_of(addresses, spread)
        records = {n.id: n for n in tools.node_registry.admitted_nodes()}
    except Exception:  # noqa: BLE001 — a node that cannot be listed is unknown
        return MemoryCheck()
    sized_by_operator, fraction = _operator_sizing(params, extra_args)
    known: list[tuple[int, str]] = []
    for node in targets[:spread]:
        record = records.get(node.id)
        capacity = node_capacity(
            node.id,
            record.address if record is not None else "",
            record.is_control_plane if record is not None else node.id == "control",
            wait,
        )
        if capacity and fraction:
            capacity = int(capacity * fraction)
        if capacity:
            known.append((capacity, node.name))
    if not known or len(targets) < spread:
        return MemoryCheck()
    capacity, where_name = min(known)
    asked = {**recipe, "model": model} if model else recipe
    weights, stated = recipe_sizes(asked, wait, estimate=sized_by_operator)
    per_weights = math.ceil(weights / spread) if weights else None
    where = f"{_gb(capacity)} on {where_name}"
    span = " per node" if spread > 1 else ""
    mac = any(n.platform.startswith("darwin/") for n in targets)
    offload = _offloads(recipe, extra_args)
    online = _quantises_online(recipe, extra_args)

    over = None  # what to say, and whether the weights alone are the reason
    if per_weights is not None and per_weights > capacity:
        over = (per_weights, True)
    elif per_weights is None and stated and stated > capacity:
        over = (stated, True)
    elif per_weights is not None and per_weights + RUNTIME_OVERHEAD_BYTES > capacity:
        over = (per_weights + RUNTIME_OVERHEAD_BYTES, False)
    elif stated and stated > capacity:
        over = (stated, False)
    if over is None:
        return MemoryCheck()
    figure, firm = over
    if mac and firm:
        reason = f"too large for this Mac's GPU memory: needs ~{_gb(figure)}, {where}"
    else:
        reason = f"needs ~{_gb(figure)}{span}, {where}"
    if firm and online:
        return MemoryCheck(
            warn=f"{reason}; the engine quantises the model while loading it, so the "
            "listed size is an estimate and it may still run"
        )
    if firm and not offload:
        return MemoryCheck(refuse=reason)
    if firm:
        return MemoryCheck(
            warn=f"{reason}; it offloads part of the model to system memory, so it may still run"
        )
    return MemoryCheck(
        warn=f"{reason} with the engine's overhead and cache (an estimate); it may still run"
    )


def recipe_sizes(
    recipe: dict[str, Any], wait: float = 0.0, estimate: bool = False
) -> tuple[int | None, int | None]:
    """``(weights, stated)``: the bytes of weight files the engine loads (exact,
    from the hub's listing) and what the recipe says a node loses to a run.
    Either is None when not known; ``estimate`` ignores the stated figure."""
    stated = None if estimate else _stated_need(recipe)
    model = str(recipe.get("model") or "")
    if not model:
        return None, stated
    patterns = _model_patterns(recipe)
    loaded = (
        _loaded_weights(model, patterns, wait)
        if wait
        else _loaded_weights(model, patterns)
    )
    return loaded, stated


def platform_refusal(
    engine: str, variant: str, arch: Iterable[str], targets: list[FleetNode]
) -> str:
    """Why this variant's image cannot run on ``targets``, or ``""``. Pure.

    Only a *known* platform refuses: a node that has not said what it is
    is not a mismatch, and the pull will say so if it is one.
    """
    published = sorted(set(arch))
    for node in targets:
        if node.platform and node.platform not in published:
            return (
                f"{engine}/{variant}'s image has no build for {node.platform} "
                f"({node.name}); it is published for {', '.join(published) or 'nothing'}"
            )
    return ""


def variants() -> list[Variant]:
    """Every engine variant the registry knows, with its image's platforms."""
    from spark_pulse.engines import get_registry

    try:
        registry = get_registry()
        return [
            Variant(
                spec.engine,
                spec.variant,
                (*(spec.arch or ()), *spec.artifacts),
                bool(registry.usable(spec)),
            )
            for spec in registry.list()
        ]
    except Exception:  # noqa: BLE001 — never break a listing
        logger.debug("engine registry unavailable; fitting against no engines")
        return []


def annotate(recipes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each recipe with its ``fit``, the fleet and the engines read once."""
    # Memory only here: the listing is what judges memory, and every other
    # caller (the plan's platform check, the pre-flight's image sizing) asks
    # about the nodes a run targets — a solo run must not reach a peer.
    nodes = fleet(with_memory=True)
    if nodes is None:
        unknown = Fit(UNKNOWN, "the node registry could not be read").to_dict()
        return [{**_with_download(r), "fit": unknown} for r in recipes]
    specs = variants()
    return [
        {**_with_download(r), "fit": fit(r, nodes, specs, recipe_need(r)).to_dict()}
        for r in recipes
    ]


# ── Memory, gathered in the background ──────────────────────────────────────

_cache: dict[tuple[str, ...], tuple[float, int | None]] = {}
_pending: set[tuple[str, ...]] = set()
_cache_lock = threading.Lock()


def _cached(
    key: tuple[str, ...], gather: Callable[[], int | None], wait: float = 0.0
) -> int | None:
    """The cached figure for ``key``, refreshed in the background when stale.

    A listing must not wait on a node or the hub: the first one reads
    nothing (and the verdict stays what the platforms made it), the next
    reads what the background gathered. A caller that acts on the answer (a
    plan that may refuse a run) passes ``wait``: seconds to wait for the
    gather when nothing is known yet, after which the figure is still unknown.
    """
    now = time.monotonic()
    started: threading.Thread | None = None
    with _cache_lock:
        hit = _cache.get(key)
        fresh = hit is not None and now - hit[0] < CACHE_SECONDS
        if fresh:
            return hit[1] if hit else None
        gathering = key in _pending
        if not gathering:
            _pending.add(key)

    if not gathering:

        def work() -> None:
            try:
                value = gather()
            except Exception as exc:  # noqa: BLE001 — unknown, never an error
                logger.debug("could not gather %s: %s", key, exc)
                value = None
            with _cache_lock:
                _cache[key] = (time.monotonic(), value)
                _pending.discard(key)

        started = threading.Thread(
            target=work, name=f"recipe-fit-{key[0]}", daemon=True
        )
        started.start()
    if wait and hit is None:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with _cache_lock:
                if key not in _pending:
                    break
            if started is not None:
                started.join(0.05)
            else:
                time.sleep(0.05)
        with _cache_lock:
            hit = _cache.get(key)
    return hit[1] if hit else None


def node_capacity(
    node_id: str, address: str, is_control: bool, wait: float = 0.0
) -> int | None:
    """What a run can have of this node's memory, from its own stats (#171)."""
    from spark_pulse import tools

    def gather() -> int | None:
        node = tools.node_service.Node(
            id=node_id, address="" if is_control else address, is_self=is_control
        )
        memory = tools.node_stats.node_memory(tools.node_service.NodeServices()(node))
        if not memory.total_bytes:
            return None
        if memory.model == tools.node_stats.MEMORY_DISCRETE:
            return memory.total_bytes
        if memory.reserve_bytes is not None:
            return max(0, memory.total_bytes - memory.reserve_bytes)
        from spark_pulse.tools.memory_budget import OS_RESERVE_BYTES

        return max(0, memory.total_bytes - OS_RESERVE_BYTES)

    key = ("node", node_id)
    return _cached(key, gather, wait) if wait else _cached(key, gather)


#: Weight files, in the order a repository is read for them: one format is
#: counted, never two, because a repository may carry the same weights twice.
_WEIGHT_PATTERNS = (["*.safetensors"], ["*.bin"], ["*.gguf"])


def recipe_need(
    recipe: dict[str, Any], wait: float = 0.0, estimate: bool = False
) -> int | None:
    """The recipe's weights plus the engine's overhead; None until known.

    A GGUF recipe counts only the file its ``--hf-file`` names (the engine's
    own :meth:`model_patterns`, as a download does since #208); any other
    counts one format of weight files in the repository. The hub's file list
    is the source, so a model that is not downloaded yet is sized too.

    A recipe that says what a run takes (``engines.<name>.memory_gib``, for
    the engine the recipe defaults to) is believed over the estimate, and
    nothing is added to it: the figure is the whole of what a node loses,
    and it is the claim the plan and the pre-flight hold the same run to. A
    repository of a picture or clip model carries text encoders, a VAE and
    often the same transformer twice (one file and a diffusers folder), so
    the sum of its weight files said "won't run" of models that were
    running. Without the figure the estimate stands, as it did.
    """
    stated = None if estimate else _stated_need(recipe)
    if stated:
        # A node's worth, as the plan's budget reads it; `memory_fit` splits a
        # total over the nodes a cluster recipe spans.
        return stated * nodes_needed(recipe)
    model = str(recipe.get("model") or "")
    if not model:
        return None
    weights, _ = recipe_sizes(recipe, wait, estimate=True)
    return weights + RUNTIME_OVERHEAD_BYTES if weights else None


_SHARD = re.compile(r"^(?P<stem>.*?)(?:-\d+-of-\d+)?\.(?P<ext>safetensors|bin)$")
_SPLIT_GGUF = re.compile(r"^(?P<stem>.*)-\d+-of-\d+\.gguf$")


def select_weights(
    files: list[tuple[str, int]], index: list[str] | None, patterns: list[str]
) -> int | None:
    """The bytes of the weight files an engine loads out of a repository's listing.

    A repository often holds the same weights more than once (``original/``,
    ``consolidated*``, a ``metal/`` copy, several quantisations), and summing
    every match counted them twice. What is loaded is: for GGUF, the one file
    the recipe names or its split set; otherwise the shards the repository's
    own ``model.safetensors.index.json`` lists, else the root-level shards of
    one family (``model`` first, else the largest). None when the listing does
    not say which, which is unknown and never a refusal. Pure.
    """
    import fnmatch

    sizes = {path: int(size or 0) for path, size in files}
    matched = (
        {p: z for p, z in sizes.items() if any(fnmatch.fnmatch(p, q) for q in patterns)}
        if patterns
        else sizes
    )
    ggufs = {p: z for p, z in matched.items() if p.endswith(".gguf")}
    if ggufs:
        if len(ggufs) == 1:
            return next(iter(ggufs.values())) or None
        stems = {m.group("stem") for p in ggufs if (m := _SPLIT_GGUF.match(p))}
        if len(stems) == 1 and all(_SPLIT_GGUF.match(p) for p in ggufs):
            return sum(ggufs.values()) or None
        return None  # several packings and none named: which one is not known
    if index:
        listed = {p: sizes[p] for p in set(index) if p in sizes}
        if len(listed) == len(set(index)):
            return sum(listed.values()) or None
    for ext in ("safetensors", "bin"):
        families: dict[str, int] = {}
        for path, size in matched.items():
            if "/" in path:
                continue
            m = _SHARD.match(path)
            if m and m.group("ext") == ext:
                families[m.group("stem")] = families.get(m.group("stem"), 0) + size
        if families:
            family = (
                "model"
                if "model" in families
                else max(families, key=lambda k: families[k])
            )
            if len(families) > 1 and family != "model":
                # Two unrelated sets and no ``model``: not the engine's to guess.
                top = sorted(families.values(), reverse=True)
                if top[0] == top[1]:
                    return None
            return families[family] or None
    return None


def _loaded_weights(repo: str, patterns: list[str], wait: float = 0.0) -> int | None:
    """What a run loads of ``repo``, from the hub's listing; None until known."""

    def gather() -> int | None:
        from spark_pulse import tools

        source = tools.models.get_source(None)
        listing = tools.models.weight_listing(repo, source, None)
        if not listing:
            return None
        files = [(f["path"], f["size"]) for f in listing.get("files", [])]
        return select_weights(files, listing.get("index"), patterns)

    key = ("loaded", repo, *patterns)
    return _cached(key, gather, wait) if wait else _cached(key, gather)


def _weights(repo: str, patterns: list[str], wait: float = 0.0) -> int | None:
    """The bytes of a repository's weight files the hub lists; None until known.

    ``patterns`` narrows the repository to the files a run takes (an engine's
    :meth:`model_patterns`, a projector's name); none counts one format of
    weight files. Cached under one key per repository and patterns, so the
    memory estimate and the disk size of the same model ask the hub once.
    """

    def gather() -> int | None:
        from spark_pulse import tools

        source = tools.models.get_source(None)
        for candidate in [patterns] if patterns else _WEIGHT_PATTERNS:
            size = tools.models.estimate_size(repo, source, None, candidate)
            if size:
                return int(size)
        return None

    key = ("weights", repo, *patterns)
    return _cached(key, gather, wait) if wait else _cached(key, gather)


# ── Disk size: what a run downloads ─────────────────────────────────────────

#: Flags that name a second repository a run downloads beside its model: a
#: draft model for speculative decoding, in vLLM's, SGLang's and llama.cpp's
#: spelling. ``--speculative-config`` carries it inside a JSON value.
_DRAFT_FLAGS = (
    "--speculative-model",
    "--speculative-draft-model-path",
    "--hf-repo-draft",
    "-hfd",
)
_SPEC_CONFIG_FLAG = "--speculative-config"
#: llama.cpp's vision projector, a file of the model's own repository.
_MMPROJ_FLAGS = ("--mmproj", "--mmproj-file")
_REPO = re.compile(r"^[A-Za-z0-9][\w.-]*/[\w.-]+$")


def _flag_values(tokens: list[str], flags: tuple[str, ...]) -> list[str]:
    """The values ``flags`` take in an argument list, ``--flag v`` or ``--flag=v``."""
    out: list[str] = []
    for i, token in enumerate(tokens):
        for flag in flags:
            if token == flag and i + 1 < len(tokens):
                out.append(tokens[i + 1])
            elif token.startswith(flag + "="):
                out.append(token[len(flag) + 1 :])
    return out


def _args_tokens(recipe: dict[str, Any]) -> list[str]:
    """The default engine's argument tail as tokens; braces a template doubles undone."""
    try:
        args = _engine_of(recipe)._block_args(recipe)
    except Exception:  # noqa: BLE001 — no engine, read the payload's own
        raw = recipe.get("args")
        args = (
            " ".join(map(str, raw))
            if isinstance(raw, (list, tuple))
            else str(raw or "")
        )
    args = args.replace("{{", "{").replace("}}", "}")
    try:
        return shlex.split(args)
    except ValueError:
        return args.split()


def download_plan(recipe: dict[str, Any]) -> list[dict[str, Any]]:
    """What a run of ``recipe`` downloads, without asking the hub. Pure.

    The model's weight files as its engine narrows them (one GGUF, or one
    format of weights); a draft model named by the arguments, when it is a
    repository other than the model; a vision projector the arguments
    name, as a file of the model's repository; and each repository the
    recipe's ``downloads`` names (role ``extra``), unless it is the model or
    one already listed. Each entry is ``{role, repo, patterns}``.
    """
    model = str(recipe.get("model") or "")
    if not model:
        return []
    plan = [{"role": "model", "repo": model, "patterns": _engine_patterns(recipe)}]
    tokens = _args_tokens(recipe)
    drafts = _flag_values(tokens, _DRAFT_FLAGS)
    for value in _flag_values(tokens, (_SPEC_CONFIG_FLAG,)):
        try:
            config = json.loads(value)
        except ValueError:
            continue
        if isinstance(config, dict) and isinstance(config.get("model"), str):
            drafts.append(config["model"])
    seen = {model}
    for draft in drafts:
        if _REPO.match(draft) and draft not in seen:
            seen.add(draft)
            plan.append({"role": "draft", "repo": draft, "patterns": []})
    for projector in _flag_values(tokens, _MMPROJ_FLAGS):
        name = projector.rsplit("/", 1)[-1]
        if name:
            plan.append(
                {"role": "mmproj", "repo": model, "patterns": [name, f"*/{name}"]}
            )
    declared = recipe.get("downloads")
    for item in declared if isinstance(declared, (list, tuple)) else []:
        repo = item.get("repo") if isinstance(item, dict) else None
        if not isinstance(repo, str) or not _REPO.match(repo) or repo in seen:
            continue
        seen.add(repo)
        patterns = item.get("patterns")
        plan.append(
            {
                "role": "extra",
                "repo": repo,
                "patterns": (
                    [str(p) for p in patterns if p]
                    if isinstance(patterns, (list, tuple))
                    else []
                ),
            }
        )
    return plan


def download_fields(
    recipe: dict[str, Any], plan: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """``download_bytes`` and ``download_parts`` for the listing.

    The total is None until every part is known: a draft that could not be
    sized would make a smaller number look like the whole.
    """
    plan = download_plan(recipe) if plan is None else plan
    parts = [
        {
            "role": p["role"],
            "repo": p["repo"],
            "bytes": _weights(p["repo"], list(p["patterns"])),
        }
        for p in plan
    ]
    known = bool(parts) and all(part["bytes"] for part in parts)
    total = sum(int(part["bytes"]) for part in parts) if known else None
    return {"download_bytes": total, "download_parts": parts}


def _with_download(recipe: dict[str, Any]) -> dict[str, Any]:
    """The listing entry without its plan, with what the plan downloads."""
    plan = recipe.get("download_plan")
    entry = {k: v for k, v in recipe.items() if k != "download_plan"}
    return {**entry, **download_fields(entry, plan if isinstance(plan, list) else None)}


def _engine_of(recipe: dict[str, Any]) -> Any:
    """The engine the recipe defaults to, as the registry builds it."""
    from spark_pulse.engines import get_registry

    registry = get_registry()
    name = str(recipe.get("engine") or "")
    return registry.engine(name, registry.variant_for(name, recipe.get("variant")))


def _model_patterns(recipe: dict[str, Any]) -> list[str]:
    """The files of the model a run takes. A listing entry has lost the engine
    blocks that name them, and carries what they said in its download plan."""
    plan = recipe.get("download_plan")
    for part in plan if isinstance(plan, list) else []:
        if part.get("role") == "model":
            return list(part.get("patterns") or [])
    return _engine_patterns(recipe)


def _engine_patterns(recipe: dict[str, Any]) -> list[str]:
    try:
        return list(_engine_of(recipe).model_patterns(recipe))
    except Exception:  # noqa: BLE001 — no patterns is "the whole repository"
        return []


def _stated_need(recipe: dict[str, Any]) -> int | None:
    """What the recipe says a run on its engine takes from a node, in bytes."""
    try:
        stated = _engine_of(recipe).block_memory_bytes(recipe)
    except Exception:  # noqa: BLE001 — no figure is "estimate it"
        stated = None
    if stated:
        return stated
    # A listing entry has no engine blocks; it carries the default engine's
    # figure at the top (`recipe_sources.summarize`).
    try:
        gib = float(recipe.get("memory_gib"))
    except (TypeError, ValueError):
        return None
    return int(gib * 2**30) if gib > 0 else None
