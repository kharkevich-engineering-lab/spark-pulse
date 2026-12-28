"""Simulated pre-flight — the real checks over a simulated host.

There is no second implementation of the checks here, for the same reason
``mock.node_service`` has no second implementation of the container service: a
parallel copy cannot catch a bug in the code it stands in for. Every verdict,
every observation and every remedy in simulation is produced by
:mod:`spark_pulse.tools.preflight` itself. Only the bytes coming back from the
node are invented.

What is invented is chosen to be *this hardware*, not a convenient fiction:

* ``nvidia-smi`` reports ``[N/A]`` for GPU memory, exactly as a DGX Spark does,
  so the unified-memory path — read ``MemAvailable`` instead, never fail the
  node — is the one simulation exercises rather than a path that only runs on
  real silicon.
* ``docker info`` lists no ``nvidia`` runtime, again exactly as a DGX Spark
  does — the toolkit is installed but registered only as an OCI hook, which is
  the path ``--gpus all`` takes. Simulating a registered runtime hid a check
  that blocked every deploy on real hardware.
* Peers hold no engine images (the simulated SSH transport seeds none), so the
  "a pull is needed, here is roughly how much" branch is what a two-node
  pre-flight actually shows.
* The control node's own ports include the ones this process listens on.

:data:`UNREACHABLE` is the seam for the other half of the reachability check: an
address in it answers the way an unplugged Spark does, with a transport failure
rather than a non-zero exit.
"""

from __future__ import annotations

from typing import Any, Callable

from spark_pulse.agent import checks as nc
from spark_pulse.mock import node_checks, profiles

from spark_pulse.tools.preflight import (  # noqa: F401 — re-exported shapes
    CHECK_DISK as CHECK_DISK,
    CHECK_DOCKER as CHECK_DOCKER,
    CHECK_FABRIC as CHECK_FABRIC,
    CHECK_GPU as CHECK_GPU,
    CHECK_IMAGE as CHECK_IMAGE,
    CHECK_INTERFACES as CHECK_INTERFACES,
    CHECK_MEMORY as CHECK_MEMORY,
    CHECK_MEMORY_SHAPE as CHECK_MEMORY_SHAPE,
    CHECK_MODEL as CHECK_MODEL,
    CHECK_ORDER as CHECK_ORDER,
    CHECK_PORTS as CHECK_PORTS,
    CHECK_REACHABILITY as CHECK_REACHABILITY,
    CHECK_TOOLKIT as CHECK_TOOLKIT,
    CHECK_SPLIT as CHECK_SPLIT,
    CHECK_VRAM as CHECK_VRAM,
    DISK_HEADROOM as DISK_HEADROOM,
    STATUS_FAIL as STATUS_FAIL,
    STATUS_PASS as STATUS_PASS,
    STATUS_WARN as STATUS_WARN,
    STATUSES as STATUSES,
    VERDICT_BLOCKED as VERDICT_BLOCKED,
    VERDICT_READY as VERDICT_READY,
    VERDICT_SLOW as VERDICT_SLOW,
    VERDICTS as VERDICTS,
    Check as Check,
    NodeTarget as NodeTarget,
    checks_for_node as checks_for_node,
    selector_names as selector_names,
    targets_for as targets_for,
    verdict_for as verdict_for,
)
from spark_pulse.tools import preflight as _real

#: Addresses that answer the way a node that is off answers: no connection at
#: all, rather than a command that failed. Tests add to it; nothing else does.
UNREACHABLE: set[str] = set()

#: Re-exported for the callers that name the simulated host's figures.
SIM_DOCKER_VERSION = node_checks.SIM_DOCKER_VERSION
SIM_DOCKER_ROOT = node_checks.SIM_DOCKER_ROOT
SIM_LISTENING_PORTS = node_checks.SIM_LISTENING_PORTS
SIM_NETDEVS = node_checks.SIM_NETDEVS
SIM_IBDEVS = node_checks.SIM_IBDEVS

SIM_IBDEV2NETDEV = node_checks.SIM_IBDEV2NETDEV
SIM_IP_ADDRESSES = node_checks.SIM_IP_ADDRESSES


class SimulatedNodeChecker:
    """A node checker that answers the pre-flight's request out of memory.

    The simulated host (:class:`~spark_pulse.mock.node_checks.SimHost`) is what
    the node would read; the reply is judged as the agent judges it. Every
    request it is asked is recorded in :attr:`requests`, so a test can assert
    that a check aimed at a peer actually left the machine.
    """

    def __init__(
        self,
        address: str,
        unreachable: bool = False,
        host: node_checks.SimHost | None = None,
    ):
        self.address = address
        self.unreachable = unreachable
        self.requests: list[nc.CheckRequest] = []
        self._host = host

    @property
    def host(self) -> node_checks.SimHost:
        if self._host is None:
            self._host = node_checks.host_for(profiles.profile_for(self.address))
            # Read here, not at import, so a test can change what the node serves.
            self._host.listening = SIM_LISTENING_PORTS
        return self._host

    def fabric(self, node_count: int = 1) -> Any | None:
        """The fabric the simulated agent's heartbeat would report."""
        from spark_pulse.tools import discovery

        if self.unreachable or self.host.fabric_output is None:
            return None
        return discovery.fabric_from_output(
            self.host.fabric_output, node_count=node_count
        )

    def check(self, request: nc.CheckRequest) -> nc.NodeChecks:
        self.requests.append(request)
        if self.unreachable:
            raise nc.NodeChecksUnavailable(
                f"no route to host {self.address}: its agent is not connected"
            )
        return node_checks.answer(request, self.host)


def checker_for(target: NodeTarget, services: Any = None) -> SimulatedNodeChecker:
    """The simulated node checker bound to ``target``.

    Takes ``services`` under the same name the real ``checker_for`` does — the
    real one resolves the node's agent through it, the mock answers out of
    memory and ignores it — so a caller reaching ``tools.preflight`` through
    the switch binds either the same way.
    """
    _ = services
    return SimulatedNodeChecker(
        target.address or "localhost",
        unreachable=target.address in UNREACHABLE,
    )


def reset() -> None:
    """Forget any simulated unreachability."""
    UNREACHABLE.clear()


def run(
    recipe_id: str = "",
    *,
    checker_factory: Callable[..., nc.Checker] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """The real pre-flight, over the simulated node checker."""
    return _real.run(
        recipe_id,
        checker_factory=checker_factory or checker_for,
        **kwargs,
    )


__all__ = [
    "CHECK_DISK",
    "CHECK_DOCKER",
    "CHECK_FABRIC",
    "CHECK_GPU",
    "CHECK_IMAGE",
    "CHECK_INTERFACES",
    "CHECK_MEMORY",
    "CHECK_MODEL",
    "CHECK_ORDER",
    "CHECK_PORTS",
    "CHECK_REACHABILITY",
    "CHECK_TOOLKIT",
    "CHECK_SPLIT",
    "CHECK_VRAM",
    "DISK_HEADROOM",
    "SIM_IBDEV2NETDEV",
    "SIM_IBDEVS",
    "SIM_IP_ADDRESSES",
    "SIM_LISTENING_PORTS",
    "SIM_NETDEVS",
    "STATUSES",
    "STATUS_FAIL",
    "STATUS_PASS",
    "STATUS_WARN",
    "UNREACHABLE",
    "VERDICTS",
    "VERDICT_BLOCKED",
    "VERDICT_READY",
    "VERDICT_SLOW",
    "Check",
    "NodeTarget",
    "SimulatedNodeChecker",
    "checker_for",
    "checks_for_node",
    "reset",
    "run",
    "selector_names",
    "targets_for",
    "verdict_for",
]
