"""Pre-flight API — what would stop this deployment, before it is attempted.

The request body is the deploy plan's, field for field, on purpose: an operator
asks the pre-flight the same question they asked the preview, so the two
answers are about the same deployment and the UI can send one form to both.

This endpoint is a report and nothing else: it starts nothing and changes
nothing. The deploy path runs the same checks itself before a create and
refuses a blocked verdict — see ``routers/deployments._preflight_gate`` — so
what an operator sees here is what the gate will decide.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from spark_pulse import tools
from spark_pulse.tools.native_runtime import NativeRuntimeError

router = APIRouter(prefix="/api/preflight", tags=["preflight"])


class PreflightRequest(BaseModel):
    """The same knobs as ``POST /api/deployments/plan``. Nothing is started."""

    recipe_id: str
    name: str = ""
    engine: str | None = None
    variant: str | None = None
    model: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    extra_args: list[str] = Field(default_factory=list)
    nodes: list[str] = Field(default_factory=list)
    allow_missing_model: bool = True
    skip_memory_fit: bool = False
    #: The nodes are only what the form showed under Automatic.
    automatic: bool = False
    #: The form's explicit ask for this many nodes, because its shape needs them.
    spread: int = 1


@router.post("/run")
def run_preflight(req: PreflightRequest):
    """Check every node the deployment would touch, and report the verdict.

    A recipe that cannot be planned at all is a 400: there is no deployment to
    check. Everything a *node* is missing comes back 200 inside the report,
    because "this node has no GPU" is an answer, not a failed request.
    """
    try:
        # A run that names no node is checked where the plan and the create
        # would put it, by the same choice (and the same shared read), not on
        # whichever node the planner falls back to.
        nodes = req.nodes or None
        placement = tools.deploy_dispatch.resolve_placement(
            req.recipe_id,
            engine=req.engine,
            variant=req.variant,
            model=req.model,
            params=req.params,
            extra_args=req.extra_args,
            nodes=nodes,
            skip_memory_fit=req.skip_memory_fit,
            automatic=req.automatic,
            spread=req.spread,
            cached=True,
        )
        if placement is not None:
            nodes = placement["nodes"]
        return tools.preflight.run(
            recipe_id=req.recipe_id,
            engine=req.engine,
            variant=req.variant,
            model=req.model,
            params=req.params,
            extra_args=req.extra_args,
            nodes=nodes,
            allow_missing_model=req.allow_missing_model,
            skip_memory_fit=req.skip_memory_fit,
        )
    except NativeRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
