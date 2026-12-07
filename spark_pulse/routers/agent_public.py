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

import threading
import time

from fastapi import APIRouter, HTTPException, Query, Request, Response

from spark_pulse.agent import bundle as agent_bundle
from spark_pulse.agent import join

router = APIRouter(prefix="/agent", tags=["agent"])

#: The only paths under ``/agent/`` that answer without a session; the auth
#: middleware reads this list, so adding a route here is an explicit act.
PUBLIC_PATHS = frozenset({"/agent/install.sh", "/agent/bundle"})


#: How often one address may fetch a bundle: it is a few megabytes built in
#: memory, served to anybody who can reach this port, so it is rationed.
BUNDLE_LIMIT = 6
BUNDLE_WINDOW_SECONDS = 60.0
_recent: dict[str, list[float]] = {}
_recent_lock = threading.Lock()


def _admit(client: str, *, now: float | None = None) -> float:
    """0 when ``client`` may fetch a bundle now, else seconds until it may."""
    now = time.monotonic() if now is None else now
    with _recent_lock:
        for key in [k for k, v in _recent.items() if not v or v[-1] < now - 60.0]:
            _recent.pop(key, None)
        stamps = [t for t in _recent.get(client, []) if t > now - BUNDLE_WINDOW_SECONDS]
        if len(stamps) >= BUNDLE_LIMIT:
            _recent[client] = stamps
            return stamps[0] + BUNDLE_WINDOW_SECONDS - now
        stamps.append(now)
        _recent[client] = stamps
        return 0.0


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
def agent_bundle_for(
    request: Request, platform: str = Query(..., description="a bundle target")
):
    """The packaged agent bundle for one target, with its SHA-256 in a header."""
    wait = _admit(request.client.host if request.client else "unknown")
    if wait:
        raise HTTPException(
            status_code=429,
            detail="too many bundle downloads from this address; try again shortly",
            headers={"Retry-After": str(int(wait) + 1)},
        )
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
        headers={
            "X-Bundle-Sha256": built.digest,
            "Cache-Control": "no-store",
            "Content-Length": str(len(built.data)),
        },
    )
