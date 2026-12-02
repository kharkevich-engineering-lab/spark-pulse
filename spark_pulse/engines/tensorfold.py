"""TensorFold's native engine, on one node or as tensor-parallel ranks.

``tensorfold-native serve`` spans machines in a fourth dialect, neither
vLLM's ``--nnodes/--node-rank`` nor SGLang's ``--dist-init-addr`` nor
llama.cpp's RPC gang: every rank runs the *same* serve line and is told which
rank it is and where rank zero's rendezvous listens::

    tensorfold-native serve <model> … --tp 2 --rank 1 --master 10.0.0.11 --master-port 29551

Every rank loads its share of the weights and joins an NCCL world over the
fabric; only rank zero answers the API. A spec asks for this with
``multi_node: {style: tensorfold}`` and ``capabilities.cluster: true``, and
without the style a second node is refused at plan time, exactly as
:class:`~spark_pulse.engines.solo.GenericEngine` refuses it.

Two things are this engine's own rather than the solo renderer's:

* **The rendezvous takes the fabric.** ``--master`` is the address rank one
  dials *and* the link the engine's own RDMA all-gathers ride, so it is the
  head's verified fabric address facing the worker when the registry holds
  one (:func:`rendezvous_address`), and the registered address otherwise.
  Nothing is probed and nothing is guessed — the same evidence, and the same
  ``/24`` reading, as :func:`spark_pulse.engines.llama_cpp.rpc_endpoint`.
* **A build may want the snapshot, not the id.** The upstream release takes a
  model id and finds it in the mounted Hugging Face cache. A build that wants
  the snapshot directory itself says ``model_arg: snapshot``; the control
  plane then resolves the directory on the node (through ``config.json``,
  which every snapshot carries) and the serve line names that path. When it
  cannot be resolved the id is rendered, as before.
"""

from __future__ import annotations

import posixpath
from typing import Any

from spark_pulse.engines.base import EngineError, LaunchScript, NodeInfo, Topology
from spark_pulse.engines.llama_cpp import FABRIC_PREFIX_BITS, _fabric_network
from spark_pulse.engines.solo import SoloEngine

#: The ``multi_node.style`` a spec declares to be rendered as TensorFold ranks.
TENSORFOLD_STYLE = "tensorfold"

#: ``tensorfold-native``'s own default for ``--master-port``; a spec's
#: ``ports.rendezvous`` wins.
DEFAULT_RENDEZVOUS_PORT = 29551

#: ``model_arg`` of a build that is handed the snapshot directory.
SNAPSHOT_MODEL_ARG = "snapshot"

#: The file whose presence stands for "this snapshot is here": every Hugging
#: Face snapshot of a model carries one, at its root.
SNAPSHOT_MARKER = "config.json"


def rendezvous_address(head: NodeInfo, workers: list[NodeInfo]) -> tuple[str, str]:
    """Which of the head's addresses the ranks rendezvous on, and why.

    The head's verified fabric address that shares a network with a worker's —
    the cable between them — else its registered address. Pure: the registry
    is the evidence, as for :func:`~spark_pulse.engines.llama_cpp.rpc_endpoint`.
    """
    registered = head.address()
    worker_networks = {
        network
        for worker in workers
        for network in (_fabric_network(a) for a in worker.fabric_addresses)
        if network is not None
    }
    for candidate in head.fabric_addresses:
        network = _fabric_network(candidate)
        if network is not None and network in worker_networks:
            return candidate, (
                f"{candidate} is on the ConnectX fabric this control plane "
                f"verified, sharing a /{FABRIC_PREFIX_BITS} with a worker"
            )
    return registered, (
        f"no verified fabric address of the head faces a worker; the ranks "
        f"rendezvous on the registered address {registered}"
    )


class TensorfoldEngine(SoloEngine):
    """``tensorfold-native serve``, solo or as ``--tp`` ranks."""

    name = "tensorfold"

    #: The shape is structural — one rank per node, every rank told the size —
    #: and ``--tp`` is not a flag the capacity check reads.
    parallelism_in_command = False

    def spans_nodes(self) -> bool:
        """Whether this spec declares the TensorFold multi-node style."""
        return self.spec.runtime.multi_node.style == TENSORFOLD_STYLE

    # -- the model: an id, or the snapshot directory ------------------------

    def resolves_model_file(self) -> bool:
        return self.spec.runtime.model_arg == SNAPSHOT_MODEL_ARG

    def choose_model_file(
        self, recipe: dict[str, Any], snapshot_files: list[str]
    ) -> tuple[str, str]:
        if SNAPSHOT_MARKER in snapshot_files:
            return SNAPSHOT_MARKER, "the snapshot's own config.json"
        return "", f"the snapshot holds no {SNAPSHOT_MARKER}"

    def _model_parts(self, resolved_model: str, model_file: str) -> list[str]:
        """The snapshot directory when the plan resolved one, else the id."""
        if not self.resolves_model_file():
            return super()._model_parts(resolved_model, model_file)
        if model_file:
            return [posixpath.dirname(model_file)]
        return [resolved_model]

    # -- size ---------------------------------------------------------------

    def supports_size(self, node_count: int) -> tuple[bool, str]:
        ok, reason = super().supports_size(node_count)
        if not ok or node_count <= 1:
            return ok, reason
        if not self.spans_nodes():
            return False, (
                f"engine '{self.spec.key}' declares cluster support but no "
                f"multi-node style, so there is nothing to render for "
                f"{node_count} nodes: tensorfold-native spans machines as "
                f"--tp ranks, which a spec asks for with "
                f"multi_node: {{style: {TENSORFOLD_STYLE}}}"
            )
        return True, ""

    # -- rendering ----------------------------------------------------------

    def render(
        self,
        recipe: dict[str, Any],
        model: str | None = None,
        params: dict[str, Any] | None = None,
        extra_args: list[str] | None = None,
        topology: Topology | None = None,
        node_rank: int = 0,
        model_file: str = "",
    ) -> LaunchScript:
        ok, reason = self.supports(recipe)
        if not ok:
            raise EngineError(reason)

        topology = topology or Topology.solo()
        if topology.size == 1:
            return super().render(
                recipe,
                model=model,
                params=params,
                extra_args=extra_args,
                topology=topology,
                node_rank=node_rank,
                model_file=model_file,
            )

        size_ok, size_reason = self.supports_size(topology.size)
        if not size_ok:
            raise EngineError(size_reason)
        if node_rank < 0 or node_rank >= topology.size:
            raise EngineError(
                f"node_rank {node_rank} is out of range for {topology.size} node(s)"
            )
        master, _ = rendezvous_address(topology.head, topology.nodes[1:])
        tail = [
            "--tp",
            str(topology.size),
            "--rank",
            str(node_rank),
            "--master",
            master,
            "--master-port",
            str(self.rendezvous_port() or DEFAULT_RENDEZVOUS_PORT),
            *self.spec.runtime.multi_node.extra_args,
        ]
        # Every rank runs the same serve line: each loads its share of the
        # weights, so the model, the window and the recipe's flags are all
        # rank one's as much as rank zero's.
        return self._serve_launch(
            recipe,
            model=model,
            params=params,
            extra_args=extra_args,
            topology=topology,
            node_rank=node_rank,
            tail=tail,
            model_file=model_file,
        )
