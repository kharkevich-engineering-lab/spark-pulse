"""Engines API — registry listing, refresh and launch rendering (dry run)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.engines import (
    EngineError,
    EngineNotFound,
    NodeInfo,
    Topology,
    get_registry,
)

from spark_pulse.engines.registry import engine_class

router = APIRouter(prefix="/api/engines", tags=["engines"])


def _summary(spec: Any) -> dict[str, Any]:
    """``spec.summary()`` with ``capabilities.serves`` as what the engine serves.

    The spec's own list is empty for every engine whose renderer makes the
    claim, which is most of them, and an empty list reads as "serves
    nothing". What a caller wants is the answer ``Engine.supports`` gives:
    the spec's kinds when it lists any, the renderer's otherwise.
    """
    summary = spec.summary()
    try:
        serves = sorted(engine_class(spec)(spec).serves)
    except EngineNotFound:  # a renderer this build lacks: the spec's word only
        serves = list(spec.capabilities.serves)
    summary["capabilities"] = {**summary["capabilities"], "serves": serves}
    return summary


class RenderNode(BaseModel):
    host: str
    ip: str = ""
    eth_if: str = ""
    ib_if: str = ""
    #: What a verified fabric apply recorded for this machine. A dry run that
    #: passes them renders the ``--rpc`` list a deploy would; one that does
    #: not sees the fallback, which is what a fleet with no apply behind it
    #: really gets.
    fabric_addresses: list[str] = Field(default_factory=list)


class RenderRequest(BaseModel):
    recipe_id: str
    engine: str | None = None
    variant: str | None = None
    model: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    extra_args: list[str] = Field(default_factory=list)
    nodes: list[RenderNode | str] = Field(default_factory=list)
    solo: bool = False


def _to_node(node: RenderNode | str) -> NodeInfo:
    if isinstance(node, str):
        return NodeInfo(host=node, ip=node)
    return NodeInfo(
        host=node.host,
        ip=node.ip,
        eth_if=node.eth_if,
        ib_if=node.ib_if,
        fabric_addresses=tuple(node.fabric_addresses),
    )


@router.get("")
def list_engines():
    """Every engine the configured indexes publish (simulation: its fixed index)."""
    registry = get_registry()
    registry.refresh_if_stale()
    return {
        "default_engine": config.default_engine,
        "indexes": registry.index_status(),
        "default_indexes": config.default_engine_indexes,
        "indexes_env_managed": config.engine_indexes_env_managed,
        "engines": [
            {
                **_summary(spec),
                "enabled": registry.enabled(spec.engine),
                "available": spec.available,
                "usable": registry.usable(spec),
            }
            for spec in registry.list()
        ],
    }


@router.post("/refresh")
def refresh_engines():
    """Re-fetch every configured engine index."""
    return get_registry().refresh(force=True)


@router.post("/render")
def render_launch(req: RenderRequest):
    """Render the per-rank launch scripts for a recipe — the dry-run primitive."""
    registry = get_registry()

    recipe = tools.recipes.get_recipe(req.recipe_id)
    if recipe is None:
        raise HTTPException(
            status_code=404, detail=f"Recipe '{req.recipe_id}' not found"
        )

    try:
        engine_name, variant = registry.select_for_recipe(
            recipe, req.engine, req.variant
        )
        engine = registry.engine(engine_name, variant)
    except EngineNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EngineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    supported, reason = engine.supports(recipe)
    if not supported:
        raise HTTPException(
            status_code=400,
            detail=f"engine '{engine_name}/{variant}' cannot run this recipe: {reason}",
        )

    nodes = [] if req.solo else [_to_node(n) for n in req.nodes]
    topology = Topology(nodes=nodes)

    try:
        ranks = [
            engine.render(
                recipe,
                model=req.model,
                params=req.params,
                extra_args=req.extra_args,
                topology=topology,
                node_rank=rank,
            ).to_dict()
            for rank in range(topology.size)
        ]
    except EngineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "recipe_id": recipe.get("id", req.recipe_id),
        "engine": engine_name,
        "variant": variant,
        "image_ref": engine.default_image(),
        "model": req.model or recipe.get("model"),
        "solo": topology.is_solo,
        "nodes": [n.host for n in nodes],
        "readiness": engine.readiness_path(),
        "metrics": engine.metrics_path(),
        "ports": engine.spec.runtime.ports.model_dump(),
        "cache_mounts": engine.cache_mounts(),
        "container": engine.container_profile(),
        "ranks": ranks,
    }


@router.get("/{engine}/{variant}")
def get_engine(engine: str, variant: str = "default"):
    """One engine variant's spec."""
    registry = get_registry()
    try:
        spec = registry.get(engine, variant)
    except EngineNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        **_summary(spec),
        "enabled": registry.enabled(spec.engine),
        "available": spec.available,
        "usable": registry.usable(spec),
        "runtime": spec.runtime.model_dump(),
        "sources": spec.sources,
        "arch": spec.arch,
        "gpu_arch": spec.gpu_arch,
        "artifacts": {p: a.model_dump() for p, a in spec.artifacts.items()},
    }


@router.get("/{engine}")
def get_engine_default_variant(engine: str):
    """One engine's spec, its default variant."""
    return get_engine(engine, "default")
