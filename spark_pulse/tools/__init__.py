"""Tool module factory — loads real or mock tools based on SIMULATION_MODE.

Set SIMULATION_MODE=1 environment variable to use mock tools.
Default: 0 (real tools — production mode).
"""

from __future__ import annotations

import os

# Real-only modules, imported here so ``tools.<name>`` resolves in both modes.
# They hold pure data, parsing and filesystem primitives with nothing to
# simulate: ``labels`` and ``atomic_json``; ``hub_cache``, which is also the
# file copied to a worker node and run by its own python, so it must stay
# importable as itself; ``deployment_records``, which picks a different *path*
# under SIMULATION_MODE but runs the same code; ``custom_files`` and
# ``custom_recipes``, which read and write the operator's own config directory
# in either mode (a customization saved through the API must read back the same
# in simulation as in production, so there is one store and not two); and
# ``recipe_schema``/``recipe_sources``, which both the real and the mock
# ``recipes`` import (they are not listed below for exactly that reason — the
# switch must not see them); ``event_log``, which is a database table written
# on the way to the broadcaster and read back by the run's own history — the
# same code and the same table in both modes, only a different database file;
# ``assistant_store``, the assistant's conversations and memory, likewise;
# ``footprints``, the peak each run was seen holding, a table and a sampler
# that reaches every node through the switch, for the same reason;
# ``host_signals``, the pressure sampler, and ``usage_history``, the GPU and
# memory one, likewise; ``metric_history``, the table all three samplers are
# kept in, likewise; ``node_events``, the
# durable timeline of what each node's host reported, a table and a poller
# that reaches every node through the switch, for the same reason;
# ``node_health``, the doctor's light checks swept over every node and kept in a
# table, likewise; ``doctor_history``, the doctor's runs and repairs kept per
# node, a table and nothing reached, likewise;
# ``helper``, typed Python over the privileged helper's protocol, reaching a node
# only through its node service, so the same code in both modes;
# ``outbound``, whether each node reaches the Hub and the registries, asked of
# every node's agent through the switch, for the same reason;
# ``setting_trials``, a table and a thread that reach everything through the
# switch, so the same code in both modes;
# ``release_check``, whether a newer release is out, which asks PyPI and no
# node, and asks nobody in simulation; ``self_update``, the control plane
# upgrading its own package, which is this process and no node, and installs
# nothing in simulation;
# ``scheduled_deploys``, which is a database table and reaches everything it
# acts on *through* the switch, so it is the same code in both modes; and
# ``reconciler``, which is a thread over the records and reaches every node
# through the switch, for the same reason; and ``node_stats``, which asks each
# node's own agent through it; ``redaction``, ``readiness``, ``placement`` and
# ``runtime_errors``, split out of ``native_runtime`` (which the mock re-exports
# from) and reaching every node through the switch, so the same code in both
# modes; ``intent``, a run's backend-neutral description, likewise;
# ``run_state``, the pure derivation of a run's one phase; and
# ``leadership``, the leader lease, imported by name and listed in neither import
# block; ``backends``, which simulation does not mock either — it swaps at
# the agent transport underneath, so the backend that runs is the real one.  Everything else must exist in both packages.
from spark_pulse.tools import agent_update as agent_update
from spark_pulse.tools import assistant_store as assistant_store
from spark_pulse.tools import atomic_json as atomic_json
from spark_pulse.tools import backends as backends
from spark_pulse.tools import custom_files as custom_files
from spark_pulse.tools import custom_recipes as custom_recipes
from spark_pulse.tools import deployment_records as deployment_records
from spark_pulse.tools import event_log as event_log
from spark_pulse.tools import doctor_history as doctor_history
from spark_pulse.tools import download_target as download_target
from spark_pulse.tools import footprints as footprints
from spark_pulse.tools import helper as helper
from spark_pulse.tools import host_signals as host_signals
from spark_pulse.tools import hub_cache as hub_cache
from spark_pulse.tools import intent as intent
from spark_pulse.tools import labels as labels
from spark_pulse.tools import node_events as node_events
from spark_pulse.tools import node_health as node_health
from spark_pulse.tools import memory_tidy as memory_tidy
from spark_pulse.tools import metric_history as metric_history
from spark_pulse.tools import node_stats as node_stats
from spark_pulse.tools import outbound as outbound
from spark_pulse.tools import placement as placement
from spark_pulse.tools import readiness as readiness
from spark_pulse.tools import reconciler as reconciler
from spark_pulse.tools import recipe_fit as recipe_fit
from spark_pulse.tools import recipe_schema as recipe_schema
from spark_pulse.tools import recipe_sources as recipe_sources
from spark_pulse.tools import redaction as redaction
from spark_pulse.tools import release_check as release_check
from spark_pulse.tools import repo_locks as repo_locks
from spark_pulse.tools import run_state as run_state
from spark_pulse.tools import usage_history as usage_history
from spark_pulse.tools import runtime_errors as runtime_errors
from spark_pulse.tools import scheduled_deploys as scheduled_deploys
from spark_pulse.tools import self_update as self_update
from spark_pulse.tools import setting_trials as setting_trials
from spark_pulse.tools import snapshot_ticket as snapshot_ticket

_sim_mode = os.environ.get("SIMULATION_MODE", "0") == "1"

if _sim_mode:
    from spark_pulse.mock import (
        cache as cache,
        recipes as recipes,
        benchmarking as benchmarking,
        mods as mods,
        docker as docker,
        registry as registry,
        discovery as discovery,
        ssh as ssh,
        node_service as node_service,
        node_registry as node_registry,
        parallelism as parallelism,
        launch_script as launch_script,
        engine_metrics as engine_metrics,
        events as events,
        fabric_plan as fabric_plan,
        native_runtime as native_runtime,
        deploy_dispatch as deploy_dispatch,
        models as models,
        images as images,
        image_size as image_size,
        node_facts as node_facts,
        preflight as preflight,
    )
else:
    from spark_pulse.tools import (
        cache as cache,
        recipes as recipes,
        benchmarking as benchmarking,
        mods as mods,
        docker as docker,
        registry as registry,
        discovery as discovery,
        ssh as ssh,
        node_service as node_service,
        node_registry as node_registry,
        parallelism as parallelism,
        launch_script as launch_script,
        engine_metrics as engine_metrics,
        events as events,
        fabric_plan as fabric_plan,
        native_runtime as native_runtime,
        deploy_dispatch as deploy_dispatch,
        models as models,
        images as images,
        image_size as image_size,
        node_facts as node_facts,
        preflight as preflight,
    )


def is_simulation() -> bool:
    """Return whether simulation mode is active."""
    return _sim_mode
