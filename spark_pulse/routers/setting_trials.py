"""Measuring a node setting before and after, on a run that already serves.

``tools.setting_trials`` has the rules. Starting one benchmarks a serving run
nine times while the setting alternates (a warm-up, then A B B A B A A B), which real users of that run
will notice; it takes minutes, estimated from the run's own speed. A trial that is cancelled, fails
or is cut short by a restart puts the setting back.
"""

from typing import Any

from fastapi import APIRouter, Body, HTTPException

from spark_pulse import tools

router = APIRouter(prefix="/api/trials", tags=["nodes"])


def _trials() -> Any:
    from spark_pulse.tools import setting_trials  # noqa: PLC0415

    return setting_trials


@router.get("")
def list_trials(node_id: str = "") -> dict[str, Any]:
    """Trials, newest first, of one node when ``node_id`` is given."""
    trials = _trials()
    return {"trials": trials.list_trials(node_id)}


@router.get("/runs")
def trial_runs(node_id: str) -> dict[str, Any]:
    """The runs on a node that a trial can measure: serving, chat, on that node."""
    trials = _trials()
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return {"runs": trials.eligible_runs(node)}


@router.get("/{trial_id}")
def get_trial(trial_id: str) -> dict[str, Any]:
    """One trial: its legs (each an ordinary benchmark), the verdict in speed,
    temperature and power, and whether the setting was put back."""
    record = _trials().get_trial(trial_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No such trial: {trial_id}")
    return record


@router.post("")
def start_trial(
    node_id: str = Body(...),
    deployment_id: str = Body(...),
    value: int = Body(..., ge=1, le=10_000),
    setting: str = Body("gpu_clock_limit"),
) -> dict[str, Any]:
    """Measure ``setting`` at ``value`` against what the node has, on a serving run.

    It starts nothing: the run named must already be serving on the node. The
    run's real users will notice, for about the run's ``minutes`` (from its own speed). 409 while another trial
    measures that node or run, 400 for anything that cannot be measured, in words
    that say why.
    """
    trials = _trials()
    try:
        return trials.start(node_id, deployment_id, value, setting)
    except trials.TrialBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except trials.TrialRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{trial_id}/cancel")
def cancel_trial(trial_id: str) -> dict[str, Any]:
    """Stop a trial now and put the setting back as it was."""
    record = _trials().cancel(trial_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No such trial: {trial_id}")
    return record


@router.post("/{trial_id}/keep")
def keep_trial(trial_id: str) -> dict[str, Any]:
    """After a completed trial: record, on the server, that the tried value stays."""
    record = _trials().keep(trial_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No such trial: {trial_id}")
    return record


@router.post("/{trial_id}/stop-restoring")
def stop_restoring_trial(trial_id: str) -> dict[str, Any]:
    """Stop trying to put a setting back. Whatever is still owed is dropped,
    with a note naming what each node may still hold and how to clear it, and
    the node and run are free for another measurement."""
    record = _trials().stop_restoring(trial_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No such trial: {trial_id}")
    return record


@router.post("/{trial_id}/apply")
def apply_trial(trial_id: str) -> dict[str, Any]:
    """After a measurement that could not tell (too much other traffic, or a
    figure missing): set the tried value on every node anyway. It was put back
    when the measurement ended; this is the person's own choice."""
    trials = _trials()
    try:
        record = trials.apply_anyway(trial_id)
    except trials.TrialBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail=f"No such trial: {trial_id}")
    return record


@router.post("/{trial_id}/undo")
def undo_trial(trial_id: str) -> dict[str, Any]:
    """After a completed trial: put each node back as it was, where it still holds
    what the trial set. A node somebody changed since is left, and the record says so.
    """
    record = _trials().undo(trial_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No such trial: {trial_id}")
    return record
