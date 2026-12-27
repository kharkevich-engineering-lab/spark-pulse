"""Benchmarking API endpoints."""

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, field_validator

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.tools import benchmark_figures

router = APIRouter(prefix="/api/benchmarks", tags=["benchmarking"])

#: A benchmark in one of these is still being written to by the background task
#: ``run_benchmark`` handed to ``execute_benchmark``, and is refused a delete:
#: the run would write its result back to a record the operator was told is
#: gone. They can delete it once it has stopped, including by failing. One a
#: restart cut short is marked failed by the benchmark sweeper, so it is never
#: stuck here.


class RunBenchmarkRequest(BaseModel):
    deployment_id: str
    recipe_id: str = ""
    recipe_name: str = ""
    params: dict = {}

    @field_validator("params", mode="before")
    @classmethod
    def validate_params(cls, values):
        """Validate and sanitize benchmark params before execution."""
        if not isinstance(values, dict):
            values = {}
        params = values.get("params", values)
        if params:
            port = params.get("port")
            if port is not None:
                try:
                    port = int(port)
                except (ValueError, TypeError):
                    raise ValueError(f"Invalid port value: {port}")
                allowed_ports = {
                    8000,
                    8001,
                    8002,
                    8003,
                    8004,
                    8005,
                    8006,
                    8007,
                    8008,
                    8009,
                    8010,
                }
                if port not in allowed_ports:
                    raise ValueError(
                        f"Port {port} not allowed. Allowed ports: {sorted(allowed_ports)}"
                    )
                values["params"] = dict(params)
                values["params"]["port"] = port
        return values


class CompareRunsRequest(BaseModel):
    run_ids: list[str]
    #: The benchmark every other is set against; the first when left out.
    base_id: str | None = None


def _viewed(records: list[dict]) -> list[dict]:
    """``records`` with their ``view``, read against the whole history.

    A benchmark's change is against the previous one of its recipe, engine,
    node count and settings, which may not be among the ones asked for.
    """
    shown = {
        r["benchmark_id"]: r
        for r in benchmark_figures.present(tools.benchmarking.list_benchmarks())
    }
    return [
        shown.get(r["benchmark_id"]) or benchmark_figures.present([r])[0]
        for r in records
    ]


@router.get("")
def list_benchmarks():
    """Return all benchmarks sorted by date descending, each with its ``view``.

    The view is what a reader needs and the server decides: the kind, whether it
    is measuring, failed, measured nothing or measured, the headline figure
    and the figures with the direction of each (higher or lower is better), the
    progress of a running one, and the change against the previous benchmark
    of the same recipe, engine, node count and settings.
    """
    return benchmark_figures.present(tools.benchmarking.list_benchmarks())


@router.get("/latest-by-recipe")
def get_latest_by_recipe():
    """Return the latest benchmark that measured something, for each recipe."""
    latest = tools.benchmarking.get_latest_by_recipe()
    shown = {r["benchmark_id"]: r for r in _viewed(list(latest.values()))}
    return {key: shown[b["benchmark_id"]] for key, b in latest.items()}


# `/latest` first: both take a recipe id as a path, since a recipe id has a
# slash in it (`bundled/qwen3.8-27b`), and the catch-all would swallow it.
@router.get("/recipe/{recipe_id:path}/latest")
def get_recipe_latest(recipe_id: str):
    """Return the latest benchmark of a recipe that measured something."""
    result = tools.benchmarking.get_recipe_latest(recipe_id)
    if result is None:
        raise HTTPException(status_code=404, detail="No benchmark data for this recipe")
    return _viewed([result])[0]


@router.get("/recipe/{recipe_id:path}")
def get_recipe_benchmarks(recipe_id: str):
    """Return all benchmarks for a specific recipe."""
    return _viewed(tools.benchmarking.get_benchmarks_for_recipe(recipe_id))


@router.get("/{benchmark_id}")
def get_benchmark(benchmark_id: str):
    """Return a single benchmark by ID, with the view a detail page reads.

    On top of the list's view: the settings it asked for, the two chat curves
    (speed against users, first-token time against prompt length) and the
    test table.
    """
    result = tools.benchmarking.get_benchmark(benchmark_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Benchmark not found")
    return benchmark_figures.detail(result, tools.benchmarking.list_benchmarks())


@router.delete("/{benchmark_id}")
def delete_benchmark(benchmark_id: str) -> dict:
    """Remove one benchmark result. 404 when there is none, 409 while it runs.

    200 with a body rather than 204, because that is what every other DELETE
    on this API answers and what ``api.ts``' one fetch wrapper can read: it
    calls ``res.json()`` on any non-error response, so a 204's empty body
    would arrive at the browser as a parse error on a request that succeeded.
    """
    record = tools.benchmarking.get_benchmark(benchmark_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Benchmark not found")
    status = str(record.get("status") or "")
    if status in tools.benchmarking.ACTIVE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"benchmark {benchmark_id} is still {status}; "
                "wait for it to finish or fail, then delete it"
            ),
        )
    if not tools.benchmarking.delete_benchmark(benchmark_id):
        # Something else removed it between the read and the write — retention,
        # or a second operator. The answer they want is the one they would have
        # got a moment earlier, not a 500.
        raise HTTPException(status_code=404, detail="Benchmark not found")
    return {"deleted": benchmark_id}


@router.post("/compare")
def compare_runs(req: CompareRunsRequest):
    """Compare multiple benchmark runs against each other.

    Only the figures at least two of them have are listed, grouped, with each
    run's change from the base (``base_id``, else the first) and a verdict by
    the figure's direction. ``settings_diff`` names what they asked for
    differently. 409 when the runs measured different kinds (chat, pictures,
    clips, embeddings), where each has its own figures, and when one of them is
    still measuring, failed or measured nothing. 400 for a ``base_id`` that is
    not one of the ids; 404 when an id has no benchmark.
    """
    if len(req.run_ids) < 2:
        raise HTTPException(
            status_code=400,
            detail="At least 2 benchmark IDs required for comparison",
        )
    if req.base_id is not None and req.base_id not in req.run_ids:
        raise HTTPException(
            status_code=400,
            detail=f"base_id {req.base_id} is not one of the benchmarks compared",
        )
    try:
        result = tools.benchmarking.compare_runs(req.run_ids, req.base_id)
    except ValueError as exc:
        # Runs of different kinds: seconds for a picture are not set beside
        # tokens a second, and the reason says which kinds were asked for.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="One or more benchmarks not found")
    return result


@router.post("")
def run_benchmark(req: RunBenchmarkRequest, background_tasks: BackgroundTasks):
    """Start a new benchmark. Returns immediately with status='running'.

    What is measured follows what the run serves: a chat run is driven by
    llama-benchy; a run of any other kind (pictures, clips, embeddings,
    speech, transcriptions, music) is timed over its own API. 409 while another
    benchmark is measuring the same run, and 409 for a kind
    with no driver (one this build does not know), in words that name the kind: llama-benchy against another endpoint would record a
    failure that says nothing about the run. Which kinds have a driver is
    ``benchmarking.DRIVERS``. The kind is read off the deployment record, which kept it
    from the recipe when the run started. An id with no record is left to the
    benchmark itself, as it always was.
    """
    if not config.benchmarking_enabled:
        # The Runs page reads no benchmarks while this is off, so one started
        # anyway ran — and on the lab failed — out of sight.
        raise HTTPException(
            status_code=409,
            detail="benchmarking is disabled; turn it on in Settings → Features",
        )
    kind = tools.recipe_schema.DEFAULT_SERVES
    deployment = tools.deployment_records.get(req.deployment_id)
    if deployment is not None:
        serves = tools.recipe_schema.serves_of(deployment)
        kind = tools.benchmarking.benchmark_kind(serves)
        if kind is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"run {req.deployment_id} serves {serves}: "
                    f"{tools.benchmarking.no_driver_reason(serves)}"
                ),
            )
    if kind == tools.recipe_schema.DEFAULT_SERVES:
        # Only a chat run needs the tool: every other kind is timed by the
        # control plane itself.
        tool = tools.benchmarking.tool_status()
        if not tool["available"]:
            raise HTTPException(
                status_code=503,
                detail=f"{tool['reason']}. Install it: {tool['install']}",
            )
    # A caller that leaves the recipe out (MCP, the CLI) still gets a benchmark
    # that can be told from others and compared with its own: the run knows.
    recipe_id, recipe_name = req.recipe_id, req.recipe_name
    if deployment is not None:
        recipe_id = recipe_id or str(deployment.get("recipe_id") or "")
        recipe_name = recipe_name or str(deployment.get("name") or "")
    try:
        record = tools.benchmarking.create_benchmark(
            deployment_id=req.deployment_id,
            params=req.params,
            recipe_id=recipe_id,
            recipe_name=recipe_name,
        )
    except tools.benchmarking.BenchmarkBusy as exc:
        # Two benchmarks on one run would each measure the other.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    background_tasks.add_task(
        tools.benchmarking.execute_benchmark, record["benchmark_id"]
    )
    return record
