"""What a node fetches over plain HTTP to join without SSH (#282, #311).

Two public paths and nothing else under ``/agent/``: the agent binary and the
agent bundle for an architecture. Neither carries a secret and neither is
trusted for being served here: the operator's command carries the SHA-256 of
every binary and of every bundle, and the node checks them before it runs or
unpacks anything. There is no installer script: the binary installs itself. The join token is
never presented on this port; it goes to the enrolment listener, over TLS, after the agent has checked the CA against
its pin.
"""

from __future__ import annotations

import threading
import time

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from spark_pulse.agent import bundle as agent_bundle
from spark_pulse.agent import join

router = APIRouter(prefix="/agent", tags=["agent"])

#: The only paths under ``/agent/`` that answer without a session; the auth
#: middleware reads this list, so adding a route here is an explicit act.
PUBLIC_PATHS = frozenset({"/agent/bin", "/agent/bundle"})


#: How often one address may fetch a bundle: it is a few megabytes built in
#: memory, served to anybody who can reach this port, so it is rationed.
BUNDLE_LIMIT = 6
BUNDLE_WINDOW_SECONDS = 60.0
#: The binary is the join command's first fetch and is retried by its curl; it
#: has a budget of its own so a join that fetches both is never short of one.
BINARY_LIMIT = 30
_recent: dict[str, list[float]] = {}
_recent_lock = threading.Lock()


def _wait_for(
    client: str, *, now: float | None = None, limit: int | None = None
) -> float:
    """0 when ``client`` may fetch a bundle now, else seconds until it may.
    Only a served bundle counts (:func:`_served`): a bad platform or a missing
    binary costs the caller nothing."""
    now = time.monotonic() if now is None else now
    with _recent_lock:
        for key in [k for k, v in _recent.items() if not v or v[-1] < now - 60.0]:
            _recent.pop(key, None)
        stamps = [t for t in _recent.get(client, []) if t > now - BUNDLE_WINDOW_SECONDS]
        _recent[client] = stamps
        if len(stamps) >= (BUNDLE_LIMIT if limit is None else limit):
            return stamps[0] + BUNDLE_WINDOW_SECONDS - now
        return 0.0


def _served(client: str) -> None:
    with _recent_lock:
        _recent.setdefault(client, []).append(time.monotonic())


@router.get("/bundle")
def agent_bundle_for(
    request: Request, platform: str = Query(..., description="a bundle target")
):
    """The packaged agent bundle for one target, with its SHA-256 in a header."""
    # The address the server sees: behind a proxy that is the proxy's, unless
    # the server is run to trust its forwarding headers (uvicorn's
    # ``--proxy-headers`` and ``--forwarded-allow-ips``), which rewrite it.
    client = request.client.host if request.client else "unknown"
    wait = _wait_for(client)
    if wait:
        raise HTTPException(
            status_code=429,
            detail="too many bundle downloads from this address; try again shortly",
            headers={"Retry-After": str(int(wait) + 1)},
        )
    target = agent_bundle.known_target(platform)
    if not target:
        raise HTTPException(
            status_code=400,
            detail=(
                f"unknown platform {platform!r}; one of "
                f"{', '.join(sorted(agent_bundle.ALL_TARGETS))}"
            ),
        )
    try:
        built = join.bundle_for(target)
    except agent_bundle.MissingAgentBinary as exc:
        raise HTTPException(
            status_code=404,
            detail=f"this control plane packages no agent for {target}",
        ) from exc
    _served(client)
    return Response(
        content=built.data,
        media_type="application/gzip",
        headers={
            "X-Bundle-Sha256": built.digest,
            "Cache-Control": "no-store",
            "Content-Length": str(len(built.data)),
        },
    )


@router.get("/bin")
def agent_binary_for(
    request: Request, platform: str = Query(..., description="a bundle target")
):
    """The packaged agent binary for one target, with its SHA-256 in a header.

    What the join command fetches and runs. Rationed apart from the bundle, with a
    larger budget: it is served to anybody who can reach this port."""
    client = "bin:" + (request.client.host if request.client else "unknown")
    wait = _wait_for(client, limit=BINARY_LIMIT)
    if wait:
        raise HTTPException(
            status_code=429,
            detail="too many downloads from this address; try again shortly",
            headers={"Retry-After": str(int(wait) + 1)},
        )
    target = agent_bundle.known_target(platform)
    if not target:
        raise HTTPException(
            status_code=400,
            detail=(
                f"unknown platform {platform!r}; one of "
                f"{', '.join(sorted(agent_bundle.ALL_TARGETS))}"
            ),
        )
    try:
        path, digest = join.binary_info(target)
    except agent_bundle.MissingAgentBinary as exc:
        raise HTTPException(
            status_code=404,
            detail=f"this control plane packages no agent for {target}",
        ) from exc
    _served(client)
    return FileResponse(
        path,
        media_type="application/octet-stream",
        headers={"X-Binary-Sha256": digest, "Cache-Control": "no-store"},
    )
