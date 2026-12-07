"""Whether each node can reach the Hugging Face Hub and its image registries (#295).

Two decisions need to know whether a node has the internet: which node a model
download may run on (``models.download_on``), and whether nodes pull images
from upstream instead of the control node's registry (``registry.host: off``).
This module lands the one fact both read.

**A node that needs neither makes no outbound request.** The agent probes only
while told to. ``Welcome`` carries :func:`welcome_fields` (``probe_outbound`` is
false unless a setting reads the fact), and a settings save that changes that
sends ``ProbeOutbound`` to every connected agent through
:func:`apply_settings_change`, so nothing waits for a reconnect.

**Unknown is not unreachable.** An agent older than the field, or one never
asked, reports no ``outbound`` at all; that is ``unknown`` here and nowhere
read as a node without internet.

The settings that read the fact belong to other issues and may not exist yet;
they are read defensively, absent meaning not in use.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

from spark_pulse import tools
from spark_pulse.config import config

logger = logging.getLogger(__name__)

__all__ = [
    "apply_in_background",
    "DEFAULT_HF_ENDPOINT",
    "Probe",
    "apply_settings_change",
    "current_probe",
    "probe_node",
    "reach_payload",
    "welcome_fields",
]

DEFAULT_HF_ENDPOINT = "https://huggingface.co"
UNKNOWN = "unknown"
_MAX_PARALLEL = 8


class Probe:
    """What a check would ask: the Hub endpoints and the registry hosts."""

    __slots__ = ("enabled", "hf_endpoints", "registries")

    def __init__(
        self,
        enabled: bool,
        hf_endpoints: tuple[str, ...],
        registries: tuple[str, ...],
    ) -> None:
        self.enabled = enabled
        self.hf_endpoints = hf_endpoints
        self.registries = registries

    def key(self) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
        return (self.enabled, self.hf_endpoints, self.registries)


def _block(name: str) -> dict[str, Any]:
    value = config._data.get(name)  # noqa: SLF001 — one read of one block
    return value if isinstance(value, dict) else {}


def _in_use() -> bool:
    """Whether any setting reads a node's reachability.

    ``models.download_on`` other than ``control`` (a node may be picked to
    download, #287) or ``registry.host: off`` (every node pulls upstream, #288).
    """
    download_on = str(_block("models").get("download_on") or "control").strip()
    host = str(
        _block("image_registry").get("host") or _block("registry").get("host") or ""
    ).strip()
    return download_on != "control" or host == "off"


def _hf_endpoints() -> tuple[str, ...]:
    """Every distinct hf_hub source's endpoint, in order; the public Hub if none."""
    seen: list[str] = []
    for source in config.model_sources:
        if source.get("type", "hf_hub") != "hf_hub":
            continue
        # An empty endpoint is the public Hub, before de-duplicating.
        endpoint = str(source.get("endpoint") or "").strip() or DEFAULT_HF_ENDPOINT
        if endpoint not in seen:
            seen.append(endpoint)
    return tuple(seen) or (DEFAULT_HF_ENDPOINT,)


def _registry_hosts() -> tuple[str, ...]:
    """The registry hosts nodes would pull engine images from upstream."""
    # Through the registry's own settings, so its default upstream applies when
    # none is configured: that is where a node pulls from, set or not.
    from spark_pulse.tools import registry as real_registry

    upstream = str(
        _block("image_registry").get("upstream") or real_registry.DEFAULT_UPSTREAM
    ).strip()
    if not upstream:
        return ()
    if "//" not in upstream:
        return (upstream.split("/")[0],)  # a bare host: the agent speaks https
    parsed = urlparse(upstream)
    # The scheme is kept: an ``http://mirror:5000`` registry must be asked over
    # http, which a bare host would not be.
    return (f"{parsed.scheme}://{parsed.netloc}",) if parsed.netloc else ()


def current_probe() -> Probe:
    """What the settings say a check is, now."""
    enabled = _in_use()
    if not enabled:
        return Probe(False, (), ())
    return Probe(True, _hf_endpoints(), _registry_hosts())


def welcome_fields() -> dict[str, Any]:
    """The ``Welcome`` fields: nothing asked of the agent unless a setting reads."""
    probe = current_probe()
    if not probe.enabled:
        return {}
    return {
        "probe_outbound": True,
        "hf_endpoints": list(probe.hf_endpoints),
        "probe_registries": list(probe.registries),
    }


#: A periodic reading older than twice the agent's interval is not a reading.
PERIODIC_SECONDS = 600
STALE_SECONDS = 2 * PERIODIC_SECONDS


def reach_payload(facts: Any | None, received_age: float = 0.0) -> dict[str, Any]:
    """A node's reachability from its facts, as the API shows it.

    No facts, facts with no ``outbound`` (an older agent, or never asked), or a
    reading older than :data:`STALE_SECONDS` are ``unknown`` throughout: a node
    checked once, long ago, must not read as checked.

    Age is never a node clock against this one: it is the age the agent says
    the reading had (its own monotonic clock) when the facts were built, plus
    ``received_age``, how long ago this control plane received those facts
    (``node_facts.facts_age``, on its own clock). ``checked_unix`` is only
    shown.
    """
    unknown: dict[str, Any] = {
        "huggingface": UNKNOWN,
        "hubs": [],
        "registries": [],
        "checked_unix": 0,
        "via_proxy": False,
    }
    if facts is None:
        return unknown
    try:
        if not facts.HasField("outbound"):
            return unknown
    except (ValueError, AttributeError):
        return unknown
    payload = _payload(facts.outbound)
    age = int(getattr(facts.outbound, "age_seconds", 0) or 0) + received_age
    if age > STALE_SECONDS:
        return unknown
    return payload


def _entry(item: Any) -> dict[str, Any]:
    """One endpoint or registry: where, whether, and why when the state misleads."""
    state = str(item.state)
    return {
        "host": str(item.host),
        "state": state if state in ("reachable", "unreachable") else UNKNOWN,
        "detail": str(getattr(item, "detail", "") or ""),
    }


def _payload(reach: Any) -> dict[str, Any]:
    state = str(getattr(reach, "huggingface", "") or UNKNOWN)
    return {
        "huggingface": state if state in ("reachable", "unreachable") else UNKNOWN,
        "hubs": [_entry(r) for r in getattr(reach, "hubs", ())],
        "registries": [_entry(r) for r in getattr(reach, "registries", ())],
        "checked_unix": int(getattr(reach, "checked_unix", 0) or 0),
        "via_proxy": bool(getattr(reach, "via_proxy", False)),
    }


def _node_ref(record: Any) -> Any:
    if getattr(record, "is_control_plane", False):
        return tools.node_service.control_node(address=record.address or "")
    return tools.node_service.node_for(
        record.address, ssh_user=getattr(record, "ssh_user", "") or ""
    )


def probe_node(record: Any, services: Any | None = None) -> dict[str, Any]:
    """Check one node now and return what it found.

    A check is asked for even when no setting reads the fact: the operator
    pressing *Check now* is the request. Raises whatever the transport raises
    for a node that cannot be asked, so the route can say so.
    """
    enabled = current_probe()
    endpoints = enabled.hf_endpoints or _hf_endpoints()
    registries = enabled.registries or _registry_hosts()
    resolver = services or tools.node_service.NodeServices()
    service = resolver(_node_ref(record))
    reach = service.probe_outbound(list(registries), False, list(endpoints), False)
    return _payload(reach)


_worker_lock = threading.Lock()
_dirty = False
_running = False
#: What the agents were last told. Only the worker moves it.
_told: Probe | None = None
#: Nodes the last send did not reach; retried until they answer or the probe
#: changes (a change sends to every node anyway).
_failed: set[str] = set()
#: Seconds between retries, then the last one repeated, for at most
#: ``len(_BACKOFF) + _EXTRA_RETRIES`` attempts. A node that never answers is told
#: at its next ``Welcome`` regardless.
_BACKOFF = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
_EXTRA_RETRIES = 6


def apply_in_background(before: Probe, after: Probe) -> None:
    """Tell the agents about a change, off the request that made it.

    One worker with a coalescing slot: a save marks the slot dirty and returns;
    the worker sends whatever :func:`current_probe` says *when it sends*, never
    the ``after`` a particular save captured, so two quick saves end with the
    agents on the latest and a slow node cannot reorder them. A node that could
    not be told is retried with backoff. ``before`` is only the baseline when
    the worker was idle.
    """
    global _dirty, _running, _told, _failed
    if before.key() == after.key():
        return
    with _worker_lock:
        _dirty = True
        _wake.set()
        if _running:
            return
        _running = True
        _told = before
        _failed = set()
    threading.Thread(target=_worker, name="outbound-fan-out", daemon=True).start()


def _worker() -> None:
    global _dirty, _running, _told, _failed
    attempts = 0
    while True:
        with _worker_lock:
            if not _dirty:
                _running = False
                return
            _dirty = False
            _wake.clear()  # only a save from here on cuts a backoff short
            told, retry = _told, set(_failed)
        now = current_probe()
        failed: set[str] = set()
        try:
            if told is not None:
                same = told.key() == now.key()
                if same and not retry:
                    pass
                else:
                    apply_settings_change(
                        told, now, only=retry if same else None, failed=failed
                    )
        except Exception:  # noqa: BLE001 — a failed fan-out must not end the worker
            logger.exception("could not tell the agents about outbound checks")
        with _worker_lock:
            _told, _failed = now, failed
            if failed and attempts < len(_BACKOFF) + _EXTRA_RETRIES:
                _dirty = True  # try the stragglers again
        if failed and attempts < len(_BACKOFF) + _EXTRA_RETRIES:
            delay = _BACKOFF[min(attempts, len(_BACKOFF) - 1)]
            attempts += 1
            _sleep(delay)
        else:
            attempts = 0  # settled, or out of attempts: no more waiting


#: Set by a save so a worker waiting out a backoff gets on with it at once.
_wake = threading.Event()


def _sleep(seconds: float) -> None:
    """Wait out a backoff, but return the moment a new save arrives."""
    _wake.wait(seconds)


def _is_transient(exc: Exception) -> bool:
    """Whether trying the same node again can help.

    A node with no agent connected is told by its ``Welcome`` when it
    connects, and an agent too old to know the op answers the same way every
    time: neither is retried. A dropped stream, a timeout and a transport
    error are.
    """
    from spark_pulse.agent.errors import (
        NodeUnreachable,
        UnreachableReason,
    )

    if isinstance(exc, NodeUnreachable):
        return exc.reason in (
            UnreachableReason.DISCONNECTED,
            UnreachableReason.TIMED_OUT,
        )
    # Transport errors only; anything else (a node that answered, a bug) is
    # logged once and not asked again.
    return isinstance(exc, (OSError, TimeoutError))


def apply_settings_change(
    before: Probe,
    after: Probe,
    only: set[str] | None = None,
    failed: set[str] | None = None,
) -> int:
    """Start or stop the checks on every connected agent after a settings save.

    Returns how many agents were told. Nothing is sent when the probe is the
    same (unless ``only`` names the nodes to retry), and a node that cannot be
    asked is added to ``failed`` (by registry id) for the caller to retry; it
    is told by its next ``Welcome`` regardless.
    """
    if before.key() == after.key() and not only:
        return 0
    try:
        records = [
            r
            for r in tools.node_registry.list_nodes()
            if not tools.node_registry.is_inert_control(r)
        ]
    except Exception as exc:  # noqa: BLE001 — a registry we cannot read
        logger.warning("could not read the node registry: %s", exc)
        return 0
    if only:
        records = [r for r in records if getattr(r, "id", "") in only]
    resolver = tools.node_service.NodeServices()

    def _tell(record: Any) -> bool:
        try:
            service = resolver(_node_ref(record))
            if after.enabled:
                service.probe_outbound(
                    list(after.registries), True, list(after.hf_endpoints), False
                )
            else:
                service.probe_outbound([], False, [], True)
            return True
        except Exception as exc:  # noqa: BLE001 — told at its Welcome at the latest
            retry = _is_transient(exc)
            logger.info(
                "could not tell %s about outbound checks%s: %s",
                getattr(record, "address", "?"),
                "" if retry else " (not retried)",
                exc,
            )
            if retry and failed is not None:
                failed.add(getattr(record, "id", ""))
            return False

    if not records:
        return 0
    with ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, len(records))) as pool:
        return sum(pool.map(_tell, records))
