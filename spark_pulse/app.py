"""FastAPI application factory for Spark Pulse."""

import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from spark_pulse.playground_limits import PlaygroundLimits
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.control_state import TermCorrupt
from spark_pulse.config import config, assert_safe_startup
from spark_pulse.engines import get_registry
from spark_pulse.leader_proxy import (
    LeaderProxy,
    ProxySignature,
    close_shared_client,
)
from spark_pulse.routers import (
    recipes,
    deployments,
    scheduled_deploys as scheduled_deploys_router,
    setting_trials as setting_trials_router,
    memory,
    cache,
    models as models_router,
    images as images_router,
    settings,
    mods,
    benchmarking,
    assistant,
    playground,
    config as config_router,
    custom_recipes as custom_recipes_router,
    custom_files as custom_files_router,
    oci as oci_router,
    discovery as discovery_router,
    agent_public,
    nodes as nodes_router,
    fabric as fabric_router,
    engines as engines_router,
    preflight as preflight_router,
    update as update_router,
    health as health_router,
)
from spark_pulse.auth import AuthMiddleware, CsrfMiddleware, router as auth_router
from spark_pulse.sse import router as sse_router
from spark_pulse import mcp_tasks, oauth, signin_policy, tools
from spark_pulse.host_guard import HostGuard
from spark_pulse import library_store
from spark_pulse.tools import leadership
from spark_pulse.tools import is_simulation
from sqlalchemy.exc import OperationalError

from spark_pulse.tools.atomic_json import StateFileError
from spark_pulse.tools.oci_registry import (
    start_background_updater,
    stop_background_updater,
)
from spark_pulse.version import get_version
from spark_pulse.mcp_http import MCP_PATH, handle_http, sse_event
from spark_pulse.mcp_http import Stream as McpStream
from spark_pulse.mcp_tools import TOOLS as MCP_TOOLS


def agent_state_dir() -> Path:
    """Where the control plane keeps its CA, its ledger and its own identity.

    Beside the node registry, because they describe the same thing from two
    sides, and outside anything a package upgrade replaces.
    """
    if is_simulation():
        # A simulated start keeps its CA and every simulated node's identity in
        # a directory that goes with the process, so trying the product leaves
        # nothing under ~/.config/spark-pulse for a later real start to read.
        return _simulation_state_dir()
    return Path.home() / ".config" / "spark-pulse" / "agent"


_SIM_STATE_DIR: Path | None = None
_SIM_PREFIX = "spark-pulse-sim-"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _sweep_simulation_state_dirs() -> None:
    """Remove the directories of simulated runs that no longer exist.

    A directory is named for the process that made it, so a server killed
    without running its exit handlers (SIGTERM, a reload, a crash) leaves one
    that the next start can tell is dead, and another live server's is left.
    """
    import shutil
    import tempfile

    for found in Path(tempfile.gettempdir()).glob(f"{_SIM_PREFIX}*"):
        pid = found.name[len(_SIM_PREFIX) :].split("-", 1)[0]
        if pid.isdigit() and not _pid_alive(int(pid)):
            shutil.rmtree(found, ignore_errors=True)


def _simulation_state_dir() -> Path:
    global _SIM_STATE_DIR
    if _SIM_STATE_DIR is None:
        import tempfile

        _sweep_simulation_state_dirs()
        _SIM_STATE_DIR = Path(tempfile.mkdtemp(prefix=f"{_SIM_PREFIX}{os.getpid()}-"))
    return _SIM_STATE_DIR


def remove_simulation_state_dir() -> None:
    """Delete this process's simulated CA and identities (shutdown)."""
    import shutil

    global _SIM_STATE_DIR
    if _SIM_STATE_DIR is not None:
        shutil.rmtree(_SIM_STATE_DIR, ignore_errors=True)
        _SIM_STATE_DIR = None


#: Simulation on a shared database would issue certificates from the real
#: cluster CA that database holds. ``tests/integration`` needs simulation on
#: PostgreSQL and says so through this.
SIM_ALLOW_DATABASE_ENV = "SPARK_PULSE_SIM_ALLOW_DATABASE"


def refuse_simulation_on_a_shared_database() -> None:
    from spark_pulse import db

    if not is_simulation() or os.environ.get(SIM_ALLOW_DATABASE_ENV):
        return
    url = db.database_url()
    if not db._is_sqlite(url):
        raise RuntimeError(
            "Simulation mode will not start on a PostgreSQL database: it would "
            "issue certificates from the real cluster's CA. Unset "
            "SPARK_PULSE_DATABASE_URL to try the simulation, or run without "
            "SIMULATION_MODE."
        )


# ── SPA serving ──────────────────────────────────────────────────────────────

_UI_DIR = Path(__file__).resolve().parent / "ui"
_INDEX_FILE = _UI_DIR / "index.html"


def _get_ui_dir() -> Path:
    if not _UI_DIR.is_dir():
        raise RuntimeError(
            f"UI directory not found at {_UI_DIR}. "
            "Build the frontend first: cd web && npm install && npm run build"
        )
    return _UI_DIR


def _ui_file(filename: str) -> str | None:
    """The built file ``filename`` names, or ``None``.

    The path is normalised and must lie inside the UI directory; a name that
    leaves it, or is no file, is ``None``.
    """
    root = str(_get_ui_dir()).rstrip(os.sep) + os.sep
    candidate = os.path.normpath(os.path.join(root, filename))
    if candidate.startswith(root) and os.path.isfile(candidate):
        return candidate
    return None


def _serve_spa(filename: str | None = None) -> FileResponse:
    """Serve static file or fall back to index.html for SPA routing."""
    found = _ui_file(filename) if filename else None
    return FileResponse(found or str(_INDEX_FILE))


# ── App factory ─────────────────────────────────────────────────────────────


async def configure_thread_pool() -> int:
    """Pin the worker-thread ceiling and return it.

    Every sync endpoint and every ``run_in_threadpool`` call shares one AnyIO
    limiter whose default is 40. Nothing anywhere says so, so exhaustion — a
    handful of blocking Docker or SSH calls is enough — presents as the whole
    API going quiet with no clue why. Setting it from config and logging the
    number makes the ceiling a stated fact.

    The limiter lives in a run-scoped variable, so this only takes effect when
    called from inside the running event loop.
    """
    import anyio.to_thread

    limiter = anyio.to_thread.current_default_thread_limiter()
    limiter.total_tokens = config.thread_pool_size
    return int(limiter.total_tokens)


#: A single-process start waits this long for a holder that crashed to lapse
#: before it concludes another process really is running on the database.
STARTUP_LEASE_WAIT_SECONDS = leadership.TTL_SECONDS + 2.0

#: Simulation skips the one-process-per-database refusal; tests of the refusal
#: set this to get it back.
ENFORCE_LEASE_ENV = "SPARK_PULSE_ENFORCE_LEASE"


def _period(
    read: Callable[[], float], real: bool = False
) -> Callable[[], float | None]:
    """How often a loop passes, read each time its health is judged (an
    operator can change an interval). ``real`` marks a loop whose simulation
    twin does not report passes: it is not judged there."""

    def now() -> float | None:
        if real and is_simulation():
            return None
        try:
            return float(read())
        except Exception:  # noqa: BLE001 — a loop without a known period is not judged
            return None

    return now


def _register_leader_loops() -> None:
    """The loops only the lease holder runs (#284). Looked up at call time so a
    test that patches a ``start_*`` is honoured."""
    register = leadership.register_loop
    register(
        "oci-updater",
        lambda: start_background_updater(),
        lambda: stop_background_updater(),
        period=_period(
            lambda: tools.oci_registry._background_check_interval(), real=True
        ),
        step_limit=600.0,
    )
    if not is_simulation():
        register(
            "agent-update",
            lambda: tools.agent_update.start_updater(),
            lambda: tools.agent_update.stop_updater(),
            period=_period(lambda: tools.agent_update.CHECK_INTERVAL_SECONDS),
            step_limit=600.0,
        )
    register(
        "engine-metrics",
        lambda: tools.engine_metrics.start_sampler(),
        lambda: tools.engine_metrics.stop_sampler(),
        period=_period(lambda: tools.engine_metrics.SAMPLE_INTERVAL_SECONDS, real=True),
    )
    register(
        "footprints",
        lambda: tools.footprints.start_sampler(),
        lambda: tools.footprints.stop_sampler(),
        period=_period(lambda: tools.footprints.SAMPLE_INTERVAL_SECONDS),
    )
    register(
        "host-signals",
        lambda: tools.host_signals.start_sampler(),
        lambda: tools.host_signals.stop_sampler(),
        period=_period(lambda: tools.host_signals.SAMPLE_INTERVAL_SECONDS),
    )
    register(
        "usage-history",
        lambda: tools.usage_history.start_sampler(),
        lambda: tools.usage_history.stop_sampler(),
        period=_period(lambda: tools.usage_history.SAMPLE_INTERVAL_SECONDS),
    )
    register(
        "node-health",
        lambda: tools.node_health.start_sampler(),
        lambda: tools.node_health.stop_sampler(),
        period=30.0,
    )
    register(
        "node-events",
        lambda: tools.node_events.start_sampler(),
        lambda: tools.node_events.stop_sampler(),
        period=_period(lambda: tools.node_events.POLL_INTERVAL_SECONDS),
    )
    # Its own thread, never the reconciler's sweep (#288).
    register(
        "registry-keeper",
        lambda: tools.registry.start_keeper(),
        lambda: tools.registry.stop_keeper(),
        period=_period(
            lambda: getattr(tools.registry, "KEEPER_INTERVAL_SECONDS"), real=True
        ),
    )
    # Benchmarks a restart cut short are failed, so they can be deleted.
    register(
        "benchmark-sweeper",
        lambda: tools.benchmarking.start_sweeper(),
        lambda: tools.benchmarking.stop_sweeper(),
        period=_period(lambda: getattr(tools.benchmarking, "SWEEP_SECONDS"), real=True),
    )
    # A setting a trial changed and a restart cut short is put back.
    register(
        "setting-trial-sweeper",
        lambda: tools.setting_trials.start_sweeper(),
        lambda: tools.setting_trials.stop_sweeper(),
        period=_period(lambda: tools.setting_trials.SWEEP_SECONDS),
    )
    # Last: the reconciler's first sweep sees a settled store.
    register(
        "reconciler",
        lambda: tools.reconciler.start_reconciler(),
        lambda: tools.reconciler.stop_reconciler(),
        period=_period(lambda: tools.reconciler.SWEEP_INTERVAL_SECONDS),
        step_limit=180.0,
    )


def _not_leader_response(exc: Exception) -> JSONResponse:
    """A write this replica may not make: 503, who leads, and when to retry."""
    lease = leadership.current()
    hint = lease.leader_hint() if lease is not None else {}
    headers = {"Retry-After": str(int(leadership.RENEW_INTERVAL_SECONDS))}
    if hint.get("leader"):
        headers["X-Spark-Pulse-Leader"] = hint["leader"]
    return JSONResponse(
        {"detail": str(exc) or "not the leader", **hint},
        status_code=503,
        headers=headers,
    )


async def _release_lease(lease: leadership.Leadership) -> None:
    """Give the lease up and uninstall it: the start-up that took it is failing."""
    try:
        await asyncio.to_thread(lease.stop)
    finally:
        leadership.uninstall(lease)


async def _acquire_before_runtime(
    lease: leadership.Leadership, stop: threading.Event | None = None
) -> None:
    """HA start-up: acquire or stand by, and wait until the stores are readable.

    Readable means this process migrated them (it won the lease and its
    ``prepare`` finished), or the schema is already current. A standby on an
    older schema keeps waiting for the leader's migration.
    """
    from spark_pulse import db

    lease.hold_for_runtime()
    await asyncio.to_thread(lease.start)

    def wait() -> None:
        announced = False
        announced_error = ""
        announced_older = False
        while True:
            if stop is not None and stop.is_set():
                return  # shut down while waiting: give up cleanly
            if lease.wait_prepared(1.0):
                return
            stored, required = db.schema_status()
            if stored is not None and stored > required:
                # A rolling upgrade: this binary was restarted after the new
                # one migrated. Its code cannot read what is there.
                if not announced_older:
                    announced_older = True
                    print(
                        f"Database schema is version {stored}, but this build "
                        f"only knows {required}: this build is older than the "
                        "database. Not starting; upgrade this replica"
                    )
                continue
            if stored is None or stored >= required:
                return  # readable: a stale failure of ours does not hold it back
            if lease.prepare_error:
                if lease.prepare_error != announced_error:
                    announced_error = lease.prepare_error
                    print(
                        f"Warning: preparing to lead failed ({announced_error}); "
                        "the runtime does not start until it succeeds"
                    )
                continue
            if not announced:
                announced = True
                print(
                    f"Database schema is version {stored}, this build needs "
                    f"{required}: waiting for the leader to migrate it"
                )

    await asyncio.to_thread(wait)


def _build_leadership(app: FastAPI) -> leadership.Leadership:
    """The lease and what holding it means for this process."""
    from spark_pulse import db

    def runtime():
        return getattr(app.state, "control_plane", None)

    def sync_ssh() -> None:
        # HA: this replica's bootstrap key and known_hosts are renderings of the
        # shared rows, refreshed on acquiring the lease (#310), as part of
        # preparing to lead. A key this replica cannot open (the wrong cluster
        # key, a key that disagrees with its public half) means it would lead
        # with an identity no node trusts: that refuses the lease and shows in
        # the leader block. Anything else is logged and the lease is kept.
        import logging

        from spark_pulse import cluster as cluster_mod
        from spark_pulse.agent import ssh_store

        try:
            ssh_store.sync_to_files(agent_state_dir(), tools.ssh.known_hosts_path())
        except cluster_mod.ClusterKeyError:
            logging.getLogger(__name__).error(
                "could not sync the SSH identity: the cluster key does not "
                "open it; not leading",
                exc_info=True,
            )
            raise
        except Exception:
            logging.getLogger(__name__).error(
                "could not sync the SSH identity", exc_info=True
            )

    def sync_library() -> None:
        # HA: recipes, mods, registries and installed OCI recipes are rows,
        # rendered back to the directories every reader uses (#314). Never
        # fatal: the files already there keep serving.
        import logging

        from spark_pulse import library_store

        try:
            library_store.sync_to_files()
        except Exception:
            logging.getLogger(__name__).error(
                "could not sync the shared recipe library", exc_info=True
            )

    def prepare(term: int) -> None:
        # In order, before an agent session is accepted: migrate (and refuse a
        # database newer than this binary), then reload the ledger's working
        # copy, which a standby holds as of its own start.
        if lease.ha:
            db.migrate()
            sync_ssh()
            sync_library()
            current = runtime()
            if current is not None:
                current.server.ledger.reload()

    def on_term(term: int) -> None:
        current = runtime()
        if lease.ha and current is not None:
            current.hub.set_epoch(term)

    def on_lose() -> None:
        # Closes every agent stream: the agents redial and are told who leads.
        current = runtime()
        if lease.ha and current is not None:
            current.loop.call_soon_threadsafe(current.hub.close_all)
        if lease.ha and not config.control_agent_enabled:
            try:
                tools.discovery.stop_announcement()
            except Exception:  # pragma: no cover - best effort
                pass

    def recover() -> None:
        # Recover deployment state from container labels: a restart loses
        # nothing the containers still know. `deploy_dispatch.list_deployments`
        # asks every node through its own agent, adopts any container it has
        # no record for, marks a record whose container is gone stopped,
        # sweeps the orphans it can now confirm gone, and persists it.
        try:
            recovered = tools.deploy_dispatch.list_deployments()
            print(f"Reconciliation complete: {len(recovered)} deployments")
        except Exception as e:
            print(f"Warning: reconciliation failed: {e}")

    def reconcile_scheduled() -> None:
        # Deployments queued behind a model download: hook up the trigger,
        # then settle whatever was waiting when the last leader stopped. Both,
        # in that order — the hook only fires for downloads this process runs,
        # and a model that arrived meanwhile would otherwise wait for ever.
        try:
            tools.models.add_finish_listener(
                tools.scheduled_deploys.on_download_finished
            )
            settled = tools.scheduled_deploys.reconcile()
            if settled:
                print(f"Settled {settled} deployment(s) that were waiting on a model")
        except Exception as e:
            print(f"Warning: could not reconcile scheduled deployments: {e}")

    def reload_ledger() -> None:
        # Right before this process leads: the runtime (and its ledger copy)
        # may have started after ``prepare`` ran, and a standby's copy is as old
        # as its own start.
        current = runtime()
        if lease.ha and current is not None:
            current.server.ledger.reload()

    def fail_stale_tasks() -> None:
        # MCP tasks a lower term left running will never finish: say so, so a
        # client polling one gets a terminal state (#286).
        try:
            ended = mcp_tasks.fail_stale(lease.term)
            if ended:
                print(f"Ended {ended} MCP task(s) a previous control plane left")
        except Exception as e:
            print(f"Warning: could not settle MCP tasks: {e}")

    def announce() -> None:
        # HA, control-only: the leader announces itself, a standby never does.
        if lease.ha and not config.control_agent_enabled:
            try:
                tools.discovery.announce_self("", config.webui_port, get_version())
            except Exception as e:
                print(f"Warning: could not announce over mDNS: {e}")

    lease = leadership.Leadership(
        url=config.advertise_url,
        prepare=prepare,
        before_ready=reload_ledger,
        settle=[announce, fail_stale_tasks, recover, reconcile_scheduled],
        on_term=on_term,
        on_lose=on_lose,
    )
    return lease


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: log the mode, check state, register this node, reconcile.
    Shutdown: stop the updater and withdraw the mDNS record."""
    import logging

    import spark_pulse

    from spark_pulse.logging_setup import configure_logging
    from spark_pulse.tools.atomic_json import harden_config_dir

    configure_logging()

    # Before anything opens the database: a new version that keeps failing to
    # start is put back here, and the backup with it (#643).
    tools.self_update.on_startup()

    refuse_simulation_on_a_shared_database()

    for tightened in harden_config_dir():
        logging.getLogger(__name__).info("Tightened permissions on %s", tightened)
    warning = spark_pulse.shared_blobs_warning()
    if warning:
        logging.getLogger(__name__).warning(warning)
    try:
        threads = await configure_thread_pool()
        print(f"Worker thread pool: {threads} threads")
    except Exception as e:  # pragma: no cover - defensive
        print(f"Warning: could not set the worker thread pool size: {e}")

    # HA: the shared settings snapshot is filled in a thread, so no request
    # meets an empty one and refreshes it on the event loop.
    from spark_pulse import config_store

    try:
        await asyncio.to_thread(config_store.warm)
    except Exception as e:
        from spark_pulse import cluster as _cluster
        from spark_pulse.config import HaConfigError

        # A key that cannot be read makes `ha_mode()` raise, and that is HA only
        # when a key is configured with PostgreSQL: a stale key path on a
        # SQLite install is not an HA refusal.
        try:
            ha = _cluster.ha_mode()
        except _cluster.ClusterKeyError:
            ha = _cluster.ha_configured()
        if ha:
            # A replica that cannot read its shared settings would refresh them
            # on the event loop at the first request and may serve the wrong
            # ones: stop where an operator is watching.
            raise HaConfigError(
                f"cannot start in HA mode: the shared settings could not be "
                f"read at startup ({e})"
            ) from e
        print(f"Warning: could not read the shared settings at startup: {e}")

    mode = "SIMULATION" if is_simulation() else "PRODUCTION"
    print(f"Spark Pulse starting in {mode} mode")

    # The engine index is the registry: asking for it starts the first fetch
    # of a fresh install (or the top-up of a stale cache) in the background,
    # so engines are there before the first request rather than after it.
    get_registry()

    # The lease comes first of everything that reads or publishes state. Single
    # process: built here and taken below, after the state file check. HA: taken
    # *now*, before any store is read, so the winner migrates first and a
    # standby waits (on an older schema) before it touches anything, then reads
    # but never publishes: no mDNS announcement, no control-node registration.
    # Installed on every replica, leader or not: a download can finish on a
    # standby, and the finish hook itself answers only on the leader.
    tools.models.add_finish_listener(tools.scheduled_deploys.on_download_finished)
    lease = _build_leadership(app)
    app.state.leadership = lease
    leadership.install(lease)
    _register_leader_loops()
    if lease.ha:
        acquiring = threading.Event()
        try:
            await _acquire_before_runtime(lease, acquiring)
        except BaseException as e:
            acquiring.set()  # the waiting thread stops with us
            print(f"FATAL: {e}")
            try:
                await asyncio.to_thread(lease.stop)
            finally:
                leadership.uninstall(lease)
            raise

    # Refuse to start on an unreadable state file. An unreadable state file is
    # not an empty cluster: coming up with an empty view while containers are
    # still running is what lets a control plane tear down live work.
    try:
        try:
            tools.deployment_records.check_state_file()
        except OperationalError as e:
            # `check_state_file` now also opens the database, and an unreachable
            # one raises from SQLAlchemy rather than as a StateFileError. Without
            # this the operator got a raw traceback instead of the sentence below,
            # which is the whole point of catching anything here.
            print(f"FATAL: cannot open the state database: {e}")
            print("FATAL: refusing to start with an empty view of running deployments.")
            raise
        except StateFileError as e:
            print(f"FATAL: cannot read deployment state file {e.path}: {e.reason}")
            if e.quarantine_path is not None:
                print(
                    f"FATAL: the unreadable file was moved aside to {e.quarantine_path}. "
                    "Inspect or restore it, then restart Spark Pulse."
                )
            print("FATAL: refusing to start with an empty view of running deployments.")
            raise
    except BaseException:
        await _release_lease(lease)
        raise

    # The lease comes before anything this process would publish: the node
    # registry, the mDNS announcement and the runtime. In HA it was taken above,
    # before any store was read; outside HA it is taken here, so a second
    # process on one database is refused before it has touched the registry.
    if not lease.ha:
        # Taken now, but no recovery, reconcile or loop until the runtime is up
        # (runtime_started below): they ask nodes through the hub.
        lease.hold_for_runtime()
        try:
            await asyncio.to_thread(
                lease.start,
                wait_for_holder=STARTUP_LEASE_WAIT_SECONDS,
                # Simulation shares one database file between a dev server, an
                # e2e run on another port and the screenshot flow, on purpose.
                refuse=not is_simulation() or bool(os.environ.get(ENFORCE_LEASE_ENV)),
            )
        except BaseException as e:
            print(f"FATAL: {e}")
            try:
                await asyncio.to_thread(lease.stop)
            finally:
                leadership.uninstall(lease)
            raise

    # Put this machine in the node registry, then say so on the LAN.
    #
    # `register_self` is idempotent and fills blanks only, so a restart never
    # overwrites an address or an interface name an operator corrected by hand.
    # The mDNS announcement carries the *minted* node id — not the hostname and
    # not the machine-id, which DGX Sparks duplicate — so a peer that finds us
    # knows which control plane it found. Both steps are best effort: a control
    # plane that cannot announce itself still runs, and its peers can still be
    # added by address.
    #
    # A control-only deployment (`control_plane.agent: off`) has no node of its
    # own to register or announce: it runs no agent and holds no GPU. A control
    # row from an earlier `auto` run stays where it is, shown as not connected.
    this_node = None
    if not config.control_agent_enabled:
        print(
            "Control-only: no agent runs on this machine and no control node "
            "is registered"
        )
        # Still announced, so a node's scan finds this control plane; the record
        # carries no node id because there is no control node to name.
        if not lease.ha:  # in HA the leader announces, once it leads (settle step)
            try:
                tools.discovery.announce_self("", config.webui_port, get_version())
            except Exception as e:
                print(f"Warning: could not announce over mDNS: {e}")
    else:
        try:
            this_node = tools.node_registry.register_self()
            print(f"Control node registered: {this_node.label} ({this_node.id[:8]})")
            announced = tools.discovery.announce_self(
                this_node.id, config.webui_port, get_version()
            )
            if announced:
                print(
                    "Announced _spark-pulse._tcp on "
                    f"{', '.join(tools.discovery.real_interface_names()) or 'no interface'}"
                )
        except Exception as e:
            this_node = None
            print(f"Warning: could not register this node: {e}")

    # Bring up the agent transport, and with it this machine's own agent.
    #
    # Every node operation goes through it, this machine's included, so it has
    # to be up before reconciliation asks anything about a container. The
    # control node is enrolled under the id the registry just minted rather
    # than a second one of its own — one machine, one identity.
    #
    # The enrollment listener is deliberately *not* opened here. It is opened
    # only for the seconds an install needs it, so a token endpoint is not
    # reachable for the life of the process.
    #
    # In simulation the resolver is the mock and never consults this, but it
    # is started anyway, on ephemeral ports: a transport only production
    # exercises is a transport nothing exercises.
    # The listener certificate is minted now, for every name this machine can
    # be dialled by. A peer checks the address its install handed it against
    # this certificate, so a name missing here is an enrolment that fails.
    from spark_pulse.agent.advertise import advertised_names

    try:
        dns_names, ip_addresses = advertised_names()
    except BaseException:
        await _release_lease(lease)
        raise
    try:
        app.state.control_plane = await agent_runtime.start_runtime(
            leadership=lease,
            directory=agent_state_dir(),
            node_id=this_node.id if this_node is not None else "",
            session_port=0 if is_simulation() else None,
            enrollment_port=0 if is_simulation() else None,
            dns_names=dns_names,
            ip_addresses=ip_addresses,
            # In simulation the resolver is the mock and never consults the
            # runtime, so this machine's own agent would be started, waited
            # for, and never asked anything. Skipped rather than tolerated:
            # every test that builds an app was paying the full connect
            # timeout for a process nothing would use.
            local_agent=not is_simulation() and config.control_agent_enabled,
        )
        control_id = app.state.control_plane.control_node_id
        print(
            "Agent transport listening on "
            f"{app.state.control_plane.server.session_port}; control node is "
            + (
                f"{control_id[:8]}"
                if control_id
                else ("simulated" if is_simulation() else "not running an agent here")
            )
        )
    except TermCorrupt as e:
        # The app still comes up, with the agent layer disabled: the operator
        # sees why in /api/config and the log, and can repair the row.
        app.state.control_plane = None
        app.state.agent_layer_error = (
            f"{e}. Repair the control.term row in the meta table, or run "
            "`spark-pulse-agent --reset-epoch` on the nodes, then restart."
        )
        import logging

        logging.getLogger(__name__).error(
            "agent layer disabled: %s", app.state.agent_layer_error
        )
    except Exception as e:
        app.state.control_plane = None
        print(f"FATAL: could not start the agent transport: {e}")
        print("FATAL: without it no node — including this one — can be reached.")
        # The lease was taken before the runtime (HA): give it up, so a standby
        # leads instead of waiting out the TTL behind a process that is dying.
        try:
            await asyncio.to_thread(lease.stop)
        finally:
            leadership.uninstall(lease)
        raise

    # A simulated fleet looks like a healthy install: every node's agent
    # enrolled and connected (mock/sim_agents.py). Before the loops, so the
    # first sweep finds them. Failing to start them leaves the fleet as it was
    # before they existed, which is a thing to say, not a reason not to start.
    app.state.sim_agents = None
    current_runtime = getattr(app.state, "control_plane", None)
    if current_runtime is not None and is_simulation():
        from spark_pulse.mock import sim_agents

        if sim_agents.enabled():
            try:
                app.state.sim_agents = await sim_agents.start(
                    current_runtime, agent_state_dir() / "sim-nodes"
                )
            except Exception as e:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).warning(
                    "the simulated agents did not start: %s", e
                )

    # Everything below this line that is a singleton (the reconciler, the
    # samplers, the sweeps, the recovery pass) belongs to whichever process
    # holds the leader lease (#284). The loops register by name; acquiring the
    # lease runs the on-acquire sequence and starts them, losing it stops them.
    # With no other replica the lease is taken here, now, and this is exactly
    # the order it always was.
    try:
        # A standby that won the lease while the runtime was starting ran its
        # on-acquire step before there was a hub to tell; tell it now.
        current = getattr(app.state, "control_plane", None)
        if lease.ha and current is not None and lease.term > 0:
            current.hub.set_epoch(lease.term)
        lease.runtime_started()
        if not lease.ha:
            # A single process leads at start, with recovery done and the loops
            # running, exactly as before the gain moved off its caller's thread.
            await asyncio.to_thread(lease.wait_settled, 600.0)
    except BaseException as e:
        # The agent runtime is already listening (and, in production, running
        # this machine's agent): a refused start must not leave them behind.
        print(f"FATAL: {e}")
        try:
            await asyncio.to_thread(lease.stop)
        except Exception as stop_error:  # pragma: no cover — best effort
            print(f"Warning: could not release the leader lease: {stop_error}")
        leadership.uninstall(lease)
        try:
            await agent_runtime.stop_runtime(getattr(app.state, "control_plane", None))
        except Exception as stop_error:  # pragma: no cover — best effort
            print(f"Warning: could not stop the agent transport: {stop_error}")
        raise
    print(
        f"Control plane role: {lease.role()} "
        f"({'HA, term ' + str(lease.term) if lease.ha else 'single process'})"
    )
    tools.self_update.confirm_started()

    yield

    # The standby proxy's connection pool belongs to this lifespan.
    await close_shared_client()

    # Cleanup on shutdown: stop the loops and give the lease up first, so a
    # standby takes over now rather than after the TTL.
    try:
        await asyncio.to_thread(lease.stop)
    except Exception as e:  # pragma: no cover — shutdown is best effort
        print(f"Warning: could not release the leader lease: {e}")
    leadership.uninstall(lease)
    tools.models.remove_finish_listener(tools.scheduled_deploys.on_download_finished)
    stop_background_updater()
    try:
        tools.agent_update.stop_updater()
    except Exception:  # pragma: no cover - best effort
        pass

    try:
        if getattr(app.state, "sim_agents", None) is not None:
            await app.state.sim_agents.stop()
    except Exception as e:  # pragma: no cover — shutdown is best effort
        print(f"Warning: could not stop the simulated agents: {e}")

    try:
        await agent_runtime.stop_runtime(getattr(app.state, "control_plane", None))
    except Exception as e:  # pragma: no cover — shutdown is best effort
        print(f"Warning: could not stop the agent transport: {e}")
    remove_simulation_state_dir()

    try:
        tools.engine_metrics.stop_sampler()
        tools.footprints.stop_sampler()
        tools.host_signals.stop_sampler()
        tools.usage_history.stop_sampler()
        tools.node_events.stop_sampler()
        tools.node_health.stop_sampler()
        tools.reconciler.stop_reconciler()
    except Exception as e:  # pragma: no cover — shutdown is best effort
        print(f"Warning: could not stop a background thread: {e}")

    # Withdraw the mDNS record rather than letting it time out, so a peer
    # browsing right after a restart does not see a node that is not there.
    try:
        tools.discovery.stop_announcement()
    except Exception as e:  # pragma: no cover — shutdown is best effort
        print(f"Warning: could not withdraw the mDNS record: {e}")

    # An upgrade ends the process with a failure status, so the unit starts
    # the new version; a clean exit would stay down.
    tools.self_update.leave_if_asked()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    # Refuse to start in a posture that silently serves: auth turned on but
    # not fully configured (fail-open), or a non-loopback bind with auth off
    # (the whole mutating API exposed to the LAN unauthenticated). Checked here
    # because every launch path constructs the app through this factory. The
    # auth guard holds on all of them; the bind guard only sees the address a
    # launcher reports in SPARK_PULSE_BIND_HOST (the CLI and systemd unit set
    # it), so a bare `uvicorn --host 0.0.0.0` without that env var is not caught.
    assert_safe_startup()
    signin_policy.log_startup()

    app = FastAPI(
        title="Spark Pulse",
        description="A control plane for NVIDIA Spark-class clusters",
        version=get_version(),
        lifespan=lifespan,
    )

    # An explicit origin list, never "*". Starlette reflects the caller's own
    # Origin back when the wildcard is combined with allow_credentials, so
    # `allow_origins=["*"]` made every page the operator visits a fully
    # privileged client of this control plane — able to stop deployments, read
    # settings, and read the answers. See `config.cors_allowed_origins`.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # A standby hands the stateful surface to the leader (#285). Added before
    # the auth and CSRF layers so it sits inside CSRF: a foreign Origin is
    # refused by the standby itself, and the leader runs auth and CSRF again.
    app.add_middleware(LeaderProxy)

    # Auth middleware (only active when auth is configured)
    app.add_middleware(AuthMiddleware)

    # Cross-origin writes are refused before authentication is even consulted,
    # because the CSRF case is precisely one where the browser *has* the
    # operator's credentials. Added after AuthMiddleware so it runs first.
    app.add_middleware(CsrfMiddleware)

    # Which Host names answer while sign-in is off. Inside ProxySignature, so a
    # proxied request is judged on the host its client sent.
    app.add_middleware(HostGuard)

    # Outermost: a request claiming to come from a standby must prove it
    # before anything else reads it.
    app.add_middleware(ProxySignature)

    # Bounds a Playground body before anything reads it.
    app.add_middleware(PlaygroundLimits)

    # API routes
    app.include_router(custom_files_router.router)
    app.include_router(custom_recipes_router.router)
    app.include_router(recipes.router)
    app.include_router(oauth.router)
    app.include_router(deployments.router)
    app.include_router(memory.router)
    app.include_router(cache.router)
    app.include_router(models_router.router)
    app.include_router(images_router.router)
    app.include_router(settings.router)
    app.include_router(mods.router)
    app.include_router(config_router.router)
    app.include_router(health_router.router)
    app.include_router(benchmarking.router)
    app.include_router(playground.router)
    app.include_router(assistant.router)
    app.include_router(oci_router.router)
    app.include_router(discovery_router.router)
    app.include_router(nodes_router.router)
    app.include_router(agent_public.router)
    app.include_router(fabric_router.router)
    app.include_router(engines_router.router)
    app.include_router(preflight_router.router)
    app.include_router(scheduled_deploys_router.router)
    app.include_router(setting_trials_router.router)
    app.include_router(update_router.router)
    app.include_router(auth_router)
    app.include_router(sse_router)

    @app.exception_handler(leadership.NotLeader)
    async def not_leader_handler(request: Request, exc: leadership.NotLeader):
        return _not_leader_response(exc)

    @app.exception_handler(library_store.PartialPush)
    async def partial_push_handler(request: Request, exc: library_store.PartialPush):
        # Some kinds are shared and some are not: neither a success nor a
        # plain failure, so the answer says "partial" and names both sides.
        # The cause (a driver error) stays in the server's log, not the body.
        logging.getLogger(__name__).error(
            "partial library push: %s", exc, exc_info=exc.__cause__
        )
        return JSONResponse(
            {
                "detail": (
                    f"the change is partial: {exc.pushed} saved, {exc.failed} not"
                ),
                "partial": True,
                "pushed": exc.pushed,
                "failed": exc.failed,
            },
            # 409, not a gateway error: the change is half applied, so a blind
            # retry is wrong (it must read first). Nothing treats 409 as
            # transient, where 502 invites an automatic retry (#442).
            status_code=409,
        )

    @app.exception_handler(leadership.WriteContended)
    async def write_contended_handler(request: Request, exc: leadership.WriteContended):
        # Contention on the lease row, not a verdict on leadership: retry.
        return JSONResponse(
            {"detail": str(exc)},
            status_code=503,
            headers={"Retry-After": "1"},
        )

    # Health check
    @app.get("/health")
    def health_check(role: str | None = None):
        # `role` is the leader lease's verdict (#284). `?role=leader` answers
        # 200 on the leader only, for a load balancer that must send agent-
        # facing and write traffic to one replica.
        """Liveness and role; `?role=leader` answers 503 on a standby."""
        mine = leadership.role()
        if role == "leader" and mine != "leader":
            return JSONResponse({"status": "ok", "role": mine}, status_code=503)
        return {"status": "ok", "role": mine}

    # Version
    @app.get("/version")
    def version():
        """The running version."""
        return {"version": get_version()}

    # The MCP catalogue for the Settings page. /mcp itself takes only an OAuth
    # token while sign-in is on, so the page — signed in with its cookie —
    # reads the same definitions here, whether or not MCP is mounted.
    @app.get("/api/mcp/tools")
    def mcp_tools_catalogue():
        """The MCP tool catalogue, for the Settings page."""
        return {"tools": [tool.definition() for tool in MCP_TOOLS]}

    # MCP over Streamable HTTP (same port, inherits the auth middleware).
    if config.mcp_enabled:

        @app.post(f"/{MCP_PATH}", include_in_schema=False)
        async def mcp_endpoint(request: Request):
            # Who may call this is the auth middleware's decision: nobody is
            # asked anything with auth off, and with it on only an OAuth
            # access token issued for this endpoint gets here.
            status, payload = await handle_http(
                await request.body(),
                request.headers,
                request.app,
                principal=getattr(request.state, "user", None),
            )
            if payload is None:
                return Response(status_code=202)
            if isinstance(payload, McpStream):

                async def events():
                    async for message in payload.messages():
                        yield sse_event(message)

                return StreamingResponse(
                    events(),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            return JSONResponse(payload, status_code=status)

        @app.api_route(
            f"/{MCP_PATH}", methods=["GET", "DELETE"], include_in_schema=False
        )
        async def mcp_no_stream(request: Request):
            # The standalone GET stream and DELETE of a session belong to the
            # Streamable HTTP revisions before 2026-07-28. This server mints
            # no session and opens no stream, and 405 is the answer every
            # revision names for that. A *browser* navigating here is another
            # matter: `/mcp` was a page once and the SPA redirects it to
            # Settings → Access, so a GET that asks for HTML gets the SPA. An MCP
            # client asks for `text/event-stream`, never `text/html`.
            accept = request.headers.get("accept", "")
            if request.method == "GET" and "text/html" in accept:
                return _serve_spa()
            return Response(status_code=405, headers={"Allow": "POST"})

        print(f"MCP server enabled at /{MCP_PATH}")

    # SPA catch-all
    @app.api_route(
        "/{filename:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"]
    )
    async def serve_static(request: Request, filename: str):
        # An unmatched API path is a 404, not the SPA.
        #
        # This route exists to hand index.html to a *browser* asking for a
        # client-side route, and it answers every method, so a mistyped or
        # removed endpoint answered `POST /api/deployment` with 200 and a page
        # of HTML. A client cannot tell that from success, and the one that
        # suffers most is the one least able to complain: an MCP tool call, or
        # a script, parsing HTML as though it were the JSON it asked for.
        # Browsers never request these prefixes for a client-side route.
        if filename.startswith(("api/", "auth/", "sse/")):
            return JSONResponse({"detail": f"Not Found: /{filename}"}, status_code=404)
        # A missing build asset is a 404 too. Handing index.html to a <script
        # type="module"> asking for a stale or misaddressed bundle — a tab left
        # open across an upgrade, whose hashes no longer exist — makes the
        # browser refuse it for its MIME type and render nothing at all.
        if filename.startswith("assets/") and _ui_file(filename) is None:
            return JSONResponse({"detail": f"Not Found: /{filename}"}, status_code=404)
        return _serve_spa(filename)

    return app


app = create_app()
