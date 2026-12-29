"""Whether a newer release of the control plane is out, and taking it (#643)."""

from fastapi import APIRouter, HTTPException

from spark_pulse import tools

router = APIRouter(prefix="/api/update", tags=["update"])


@router.get("")
def get_update():
    """The running version and the newest release on PyPI."""
    return tools.release_check.status()


@router.get("/upgrade")
def get_upgrade():
    """Whether the control plane can upgrade itself, and its last attempt."""
    return tools.self_update.plan()


@router.post("/upgrade", status_code=202)
def start_upgrade(req: dict | None = None):
    """Back up, install the newest release, and restart on it."""
    try:
        return tools.self_update.start(
            confirm_busy=bool((req or {}).get("confirm_busy"))
        )
    except tools.self_update.CannotUpgrade as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
