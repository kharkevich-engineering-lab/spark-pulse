"""What a node fetches over plain HTTP to join without SSH (#282, #311).

Two public paths and nothing else under ``/agent/``: the installer script and
the agent bundle for an architecture. Neither carries a secret and neither is
trusted for being served here: the operator's command carries the SHA-256 of
the script and of every bundle, and the node checks them before it runs or
unpacks anything. The join token is never presented on this port; it goes to
the enrolment listener, over TLS, after the agent has checked the CA against
its pin.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Response

from spark_pulse.agent import bundle as agent_bundle
from spark_pulse.agent import join

router = APIRouter(prefix="/agent", tags=["agent"])

#: The only paths under ``/agent/`` that answer without a session; the auth
#: middleware reads this list, so adding a route here is an explicit act.
PUBLIC_PATHS = frozenset({"/agent/install.sh", "/agent/bundle"})


@router.get("/install.sh")
def install_script() -> Response:
    """The join installer. Trusted only by the hash in the operator's command."""
    data = join.script_bytes()
    return Response(
        content=data,
        media_type="text/x-shellscript",
        headers={
            "X-Script-Sha256": join.script_sha256(),
            "Cache-Control": "no-store",
        },
    )


@router.get("/bundle")
def agent_bundle_for(platform: str = Query(..., description="a bundle target")):
    """The packaged agent bundle for one target, with its SHA-256 in a header."""
    targets = sorted(agent_bundle.TARGETS.values())
    if platform not in targets:
        raise HTTPException(
            status_code=400,
            detail=f"unknown platform {platform!r}; one of {', '.join(targets)}",
        )
    try:
        built = join.bundle_for(platform)
    except agent_bundle.MissingAgentBinary as exc:
        raise HTTPException(
            status_code=404,
            detail=f"this control plane packages no agent for {platform}",
        ) from exc
    return Response(
        content=built.data,
        media_type="application/gzip",
        headers={"X-Bundle-Sha256": built.digest, "Cache-Control": "no-store"},
    )
