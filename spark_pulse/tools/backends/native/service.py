"""A Mac's service, answering what the run lifecycle asks of any node.

The lifecycle (``backends/docker/lifecycle.py``) reads, stops and judges a rank
through its node's service, by the rank's name. On a Mac a rank is a launchd
job and the agent has operations of its own for it. This puts them behind the
names the lifecycle already uses, so a run on a Mac is stopped, listed, checked
and recovered by the same code as any other.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from spark_pulse import tools

logger = logging.getLogger(__name__)


class MacRunService:
    """A Mac's node service, with the container questions put to launchd.

    Everything else (its models, its stats) goes to the node's own service.
    Creating a container does too, and the agent refuses it.
    """

    def __init__(self, service: Any):
        self._service = service

    def __getattr__(self, name: str) -> Any:
        if name == "_service":  # not set yet: a copy, before its state
            raise AttributeError(name)
        return getattr(self._service, name)

    def get_container_status(self, name: str) -> dict[str, Any]:
        return self._service.get_native_status(name)

    def stop_container(self, name: str, timeout: int = 30) -> bool:
        """Stop a run. How long it may take is the agent's, not ``timeout``'s."""
        del timeout
        return self._service.stop_native(name)

    def list_managed_containers(self, labels: dict[str, str] | None = None) -> Any:
        return self._service.list_native(labels)

    def list_snapshot(self, repo_path: str, *args: Any, **kwargs: Any) -> Any:
        """A repository of this machine's cache, looked for in the Mac's: the
        two homes are at different paths."""
        home = str(Path.home()) + "/"
        if repo_path.startswith(home):
            repo_path = "~/" + repo_path[len(home) :]
        return self._service.list_snapshot(repo_path, *args, **kwargs)

    def get_logs(self, name: str, tail: int = 200) -> str:
        text = self._service.get_native_logs(name, tail)
        # The words the lifecycle knows an absent rank by, so that the output
        # kept at teardown is shown instead.
        if text == f"Run '{name}' not found":
            return f"Container '{name}' not found"
        return text

    def probe_serve_process(self, name: str, patterns: Any) -> Any:
        """Alive, without asking again.

        The lifecycle asks this of a rank it has just read as running, to learn
        whether the engine outlived by its container is still there. Here the
        job is the engine, so that read was the answer; a second one could only
        catch a death the next pass reports properly.
        """
        del name, patterns
        return SimpleNamespace(answered=True, alive=True, detail="")


def run_service(address: str, service: Any) -> Any:
    """``service`` as the run lifecycle should use it for ``address``."""
    return MacRunService(service) if _is_mac(address) else service


def _is_mac(address: str) -> bool:
    """Whether ``address`` is a registered Mac. Unknown is not a Mac.

    Wrong in that direction is safe: a Mac's agent refuses a container
    question, and the lifecycle reads a refusal as a node that did not say.
    """
    try:
        if tools.node_service.is_local_address(address):
            record = tools.node_registry.self_node()
        else:
            record = next(
                (
                    node
                    for node in tools.node_registry.list_nodes()
                    if address == node.address or address in node.fabric_addresses
                ),
                None,
            )
        return record is not None and tools.node_facts.is_mac(record.id)
    except Exception as exc:  # noqa: BLE001 — a registry that cannot be read
        logger.warning("could not tell whether %r is a Mac: %s", address, exc)
        return False
