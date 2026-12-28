"""Mock deployment dispatcher — the real router over the mock runtime.

The dispatcher only decides *which* module handles a call and reaches them
through ``spark_pulse.tools``, so simulation mode already swaps the
implementations underneath it. Re-exported here so the real/mock pairing stays
complete and ``tools.deploy_dispatch`` resolves in both modes.
"""

from spark_pulse.tools.deploy_dispatch import (
    check_liveness as check_liveness,
    create_deployment as create_deployment,
    delete_deployment as delete_deployment,
    get_deployment as get_deployment,
    get_logs as get_logs,
    guard_stopped as guard_stopped,
    list_deployments as list_deployments,
    normalize_nodes as normalize_nodes,
    plan_deployment as plan_deployment,
    claimed as claimed,
    forget_placements as forget_placements,
    resolve_placement as resolve_placement,
    stop_deployment as stop_deployment,
)
