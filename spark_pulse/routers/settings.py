"""Settings API.

Three kinds of setting live here, and they are kept apart on purpose.

**Editable** — the allowlist below. Anything not on it cannot be written,
because ``config.update`` writes straight into settings.json and settings.json
is where ``auth_enabled`` and ``oidc_client_secret`` are read from. Without the allowlist, ``PUT /api/settings {"auth_enabled": false}``
turns authentication off, which would make this endpoint the way past every
other check in the system.

**Reported but not editable** — the ``environment`` and ``cluster`` blocks. An operator has to be able to *see* how the process is configured
to make sense of anything else: which database it is on, whether authentication
is active, which origins may call it and whether this control plane has a second
node to deploy across. Showing that is not the same as letting the browser
change it, and the ones that would be dangerous to change are exactly the ones
worth showing.

**Secret** — never reported at all, only replaced. ``hf_token`` comes back
masked; the raw value leaves this process only in a deployment's environment.
"""

import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException

from spark_pulse import cluster, tools
from spark_pulse.agent.node_tuning import TUNING_IDS
from spark_pulse.config import (
    ASSISTANT_APPROVALS,
    MEMORY_GUARD_MODES,
    STALL_EVENT_MS_MAX,
    STALL_EVENT_MS_MIN,
    SWEEP_INTERVAL_MAX,
    SWEEP_INTERVAL_MIN,
    _SETTINGS_PATH,
    config,
)
from spark_pulse.version import get_version
from spark_pulse.engines import reset_registry

router = APIRouter(prefix="/api/settings", tags=["settings"])

_ALLOWED_SECRET_KEYS = {"hf_token"}

#: The settings this endpoint may change.
#:
#: ``env_managed``, ``environment`` and ``cluster`` are absent on purpose: they
#: are reports (which fields the environment owns, how the process is
#: configured, what the registry actually holds), none of them a field.
#:
#: A nested block (``docker`` ...) is merged onto the stored block and
#: ``unset`` removes stored keys: see ``Config.apply``.
_ALLOWED_SETTING_KEYS = frozenset(
    {
        "default_port_range_start",
        "default_port_range_end",
        "webui_port",
        "agent_auto_update",
        "update_check",
        "self_update",
        "job_retention_days",
        "deploy_ready_timeout_seconds",
        "docker_pull_stall_timeout_seconds",
        "benchmarking_enabled",
        "playground_enabled",
        "assistant_enabled",
        "assistant_model",
        "assistant_approval",
        "assistant_memory",
        "default_engine",
        "engine_indexes",
        "engine_index_cache_ttl_seconds",
        "engines",
        "docker",
        "mod",
        "models",
        "memory",
        "doctor",
        "image_registry",
    }
)

#: The keys the ``docker:`` block may carry.
#:
#: A second allowlist, because ``docker`` is a nested dict and an outer
#: allowlist that stops at its name would let anything through underneath it.
#: It is also what keeps dead settings dead: ``cluster_image``, ``ray_port``
#: and ``gpu_count`` sat in this block and in the UI with no reader anywhere in
#: the backend — a form that looked like configuration and configured nothing.
_ALLOWED_DOCKER_KEYS = frozenset(
    {
        "privileged",
        "memory_limit_gb",
        "memory_swap_limit_gb",
        "shm_size_gb",
        "pids_limit",
        "nofile_limit",
        "cache_dirs",
        "keep_entrypoint",
        "ipc_host",
        "network_host",
        "devices",
        "cap_add",
        "ulimits",
    }
)

#: The keys the ``mod:`` block may carry.
_ALLOWED_MOD_KEYS = frozenset({"network_policy"})

_MOD_NETWORK_POLICIES = ("allow", "warn", "deny")

#: The keys the `models:` block may carry: where a download runs, and how a
#: model is copied from one node to another.
_ALLOWED_MODELS_KEYS = frozenset({"download_on", "replicate_via", "narrow_after_start"})

_REPLICATE_VIA = ("auto", "rsync", "pull")

#: The keys the `image_registry:` block may carry (#288): where the registry
#: runs. Its port, address, mode and upstream stay reported, not editable, since
#: a change to any of them rebuilds the container.
_ALLOWED_IMAGE_REGISTRY_KEYS = frozenset({"host"})


def _checked_registry_host(value: Any) -> str:
    """``image_registry.host``: ``control``, ``off`` or a registered node's id."""
    from spark_pulse.tools import registry

    host = "" if value is None else str(value).strip()
    if not host:
        # null or empty clears the field back to its default.
        return ""
    if host in (registry.HOST_CONTROL, registry.HOST_OFF):
        return host
    known = {
        n.id: n
        for n in tools.node_registry.admitted_of(tools.node_registry.list_nodes())
    }
    node = known.get(host)
    if node is None:
        raise HTTPException(
            status_code=400,
            detail=f"image_registry.host names {host!r}, which is not a registered "
            "node; use control, off or the id of a node on the Nodes page",
        )
    if node.is_control_plane:
        return registry.HOST_CONTROL
    if not node.address:
        raise HTTPException(
            status_code=400,
            detail=f"image_registry.host names node {host!r}, which has no agent "
            "to run a registry yet",
        )
    return host


#: The keys the `doctor:` block may carry (#271): how often the health sweep
#: runs, in seconds, 0 being off.
_ALLOWED_DOCTOR_KEYS = frozenset({"sweep_interval_seconds"})


#: The keys the `memory:` block may carry: three booleans, a wait in seconds,
#: and `node_tuning`, a list of ids from the doctor's catalogue.
_ALLOWED_MEMORY_KEYS = frozenset(
    {
        "compact_before_launch",
        "compact_beside_runs",
        "check_before_launch",
        "launch_wait_seconds",
        "lazy_nccl_communicators",
        "node_tuning",
        "stall_event_ms",
        "guard",
    }
)


UNPARSEABLE = "(unparseable)"


def _redacted(url: str) -> str:
    """A database URL as it is shown: where it points, never who it signs in as.

    ``postgresql+psycopg://user:secret@host/db?password=x`` is configuration an
    operator needs to see and a credential a page anyone can look over must not
    show. The user, the password and the query (where a driver takes a
    ``password=``) are dropped, leaving the scheme, host, port and database; a
    file database is its path with the home directory as ``~``, like the
    configuration file's.
    """
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return UNPARSEABLE
    backend = parts.scheme.split("+", 1)[0].lower()
    if backend == "sqlite" and not parts.netloc:
        # `sqlite:////abs/path` parses to `//abs/path`; `sqlite:///rel` to `/rel`.
        path = parts.path[1:] if parts.path.startswith("//") else parts.path
        home = str(Path.home())
        if path.startswith(home + "/"):
            return f"{parts.scheme}:///~{path[len(home):]}"
        return url.split("?", 1)[0]
    # Anything else is shown only when it parses into a known scheme with a
    # host part: `postgresql:user:pw@host/db` (no `//`) leaves the credentials
    # in the path, where nothing can tell them from a database name.
    if backend not in ("postgresql", "postgres") or not parts.netloc:
        return UNPARSEABLE
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if port:
        host = f"{host}:{port}"
    return f"{parts.scheme}://{host}{parts.path}"


def _docker_block(src: Any = config) -> dict:
    """The ``docker:`` block, allowlisted keys only, defaults filled in.

    Defaults come from ``config``, not from the form: a field showing 110 GB
    because the JSX says 110 tells the operator nothing about what this machine
    will actually do. Reporting only allowlisted keys also means a settings
    file carrying a stale one does not fail its own round trip.
    """
    return {
        "privileged": src.docker_privileged,
        "memory_limit_gb": src.docker_memory_limit_gb,
        "memory_swap_limit_gb": src.docker_memory_swap_limit_gb,
        "shm_size_gb": src.docker_shm_size_gb,
        "pids_limit": src.docker_pids_limit,
        "nofile_limit": src.docker_nofile_limit,
        "cache_dirs": src.docker_cache_dirs,
        "keep_entrypoint": src.docker_keep_entrypoint,
    }


def _environment_block() -> dict:
    """How this process is configured. Reported, never written from here.

    The database comes from :func:`spark_pulse.db.database_url`, not from
    ``config.database_url``, because those are two different answers and only
    one of them is true. ``config`` reads settings.json alone; the *engine*
    resolves ``SPARK_PULSE_DATABASE_URL`` first, then settings.json, then the
    default file. Reporting config's view meant a process told to use
    PostgreSQL by its environment — which is how a systemd unit or a container
    sets it — displayed "sqlite" on the very page an operator opens to find out
    which database they are on. Every table was in PostgreSQL while this said
    otherwise; the e2e job's backend check is what caught it.
    """
    from spark_pulse import db

    resolved = db.database_url()
    return {
        "database_url": _redacted(resolved),
        "database_backend": resolved.split("://", 1)[0] if resolved else "sqlite",
        "external_url": config.external_url,
        "cors_allowed_origins": config.cors_allowed_origins,
        "auth_enabled": config.auth_enabled,
        "oidc_provider_url": config.oidc_provider_url,
        "control_agent": config.control_agent,
        "advertise_url": config.advertise_url,
        "leader": _leader_block(),
        # Where settings and secrets are read from (#292), and which fields
        # *this process's* environment pins. Overrides are per replica, not
        # shared state: another replica may report a different list.
        "config_store": "database" if cluster.ha_configured() else "files",
        "env_overrides": config.env_managed,
        "mcp_enabled": config.mcp_enabled,
        "mcp_path": config.mcp_path,
        "version": get_version(),
        "settings_path": str(_SETTINGS_PATH).replace(str(Path.home()), "~", 1),
        # What this process's environment decides, whatever the page can edit:
        # a field and the variable behind it.
        "environment_decides": _environment_decides(),
        # The control node's own image registry: how a worker node gets an
        # engine image without every node pulling from the internet. It had no
        # UI at all, so "why is this node still pulling" had no answer on any
        # page. Reported rather than editable — a change to the mode or the
        # address needs the registry container rebuilt, which is not something
        # a form field should imply it did.
        "image_registry": _image_registry(),
        "machines": _machines(),
    }


def _machines() -> dict[str, int]:
    """How many of each kind of machine the install has, so the page can leave
    out an option none of them can use.

    ``other`` is a Linux machine on ARM, which may be a DGX Spark, and any node
    that never said what it is: unknown is not "cannot use it". A DGX Spark is
    never x86, so ``pc`` is certain.
    """
    counts = {"mac": 0, "pc": 0, "other": 0}
    try:
        nodes = tools.node_registry.admitted_of(tools.node_registry.list_nodes())
        for node in nodes:
            platform = tools.node_facts.platform_of(node.id)
            if platform.startswith("darwin/"):
                counts["mac"] += 1
            elif platform == "linux/amd64":
                counts["pc"] += 1
            else:
                counts["other"] += 1
    except Exception:
        # As the cluster block: the report must not fail the page, and what
        # could not be read hides nothing.
        return {"mac": 0, "pc": 0, "other": 1}
    return counts


def _environment_decides() -> dict[str, str]:
    """Every value this process's environment fixes, by the variable that does:
    the editable fields, and the few read-only ones an operator also sets there."""
    import os

    fixed = dict(config.env_fixed)
    for field, var in (
        ("database", "SPARK_PULSE_DATABASE_URL"),
        ("control_agent", "SPARK_PULSE_CONTROL_AGENT"),
        ("engine_indexes", "SPARK_PULSE_ENGINE_INDEXES"),
        ("mcp_enabled", "SPARK_PULSE_MCP_ENABLED"),
        ("auth_enabled", "SPARK_PULSE_AUTH_ENABLED"),
    ):
        if os.environ.get(var) is not None:
            fixed[field] = var
    return fixed


def _leader_block() -> dict:
    """The leader lease as this process sees it (#284): who leads, which term,
    and whether this replica does. Read from memory, never the database."""
    from spark_pulse.tools import leadership

    lease = leadership.current()
    if lease is None:
        return {
            "mode": "single",
            "role": "leader",
            "holder": "",
            "url": "",
            "term": 0,
            "this_replica": "",
            "error": "",
        }
    return lease.holder_summary()


def _image_registry() -> dict:
    """The control node's registry settings, as they resolve right now."""
    try:
        from spark_pulse.tools import registry

        host = registry.resolve_host()
        reason = registry.unavailable_reason()
        base = {
            "host": host,
            "host_default": registry.default_host(),
            "host_warning": registry.host_warning(host),
        }
        if reason:
            return {
                **base,
                "available": False,
                "reason": registry.reason_code(reason),
            }
        resolved = registry.load_settings()
    except Exception:  # pragma: no cover - the report must not fail the page
        return {}
    return {
        **base,
        "mode": resolved.mode,
        "address": resolved.address,
        "port": resolved.port,
        "upstream": resolved.upstream if resolved.mode == "proxy" else "",
    }


def _cluster_block() -> dict:
    """Whether cluster-only recipes are offered, and what decided it.

    The condition is the cluster, not the switch. An operator who enrolled a
    second Spark has a cluster; the recipes page calling every multi-node
    recipe "unavailable" until they find a toggle on another page is the
    defect this block exists to remove. There is no switch to force them on:
    a recipe that needs more nodes than there are says so and points at joining
    one.

    A peer that is merely out of contact still counts. Availability that
    flickers with a heartbeat would fold the recipes away mid-session, and
    unknown is not gone; a peer marked ``dead`` is the one that does not count.
    ``node_count`` includes the machine this process runs on, which is one node
    whether or not the registry has caught up with saying so, unless its row is
    marked not schedulable (#277): a node no run lands on is not capacity.
    """
    try:
        nodes = tools.node_registry.list_nodes()
        # schedulable_of drops an inert control row, so it is never counted.
        # A Mac runs no container yet, so it is no capacity either.
        live = tools.node_facts.without_macs(tools.node_registry.schedulable_of(nodes))
    except Exception:
        # The report must not fail the page: a settings screen that 500s
        # because the registry is unreadable hides every other answer on it.
        nodes, live = [], []
    peers = [n for n in live if not n.is_control_plane]
    control = next((n for n in nodes if n.is_control_plane), None)
    # The control row counts unless it is marked unschedulable; its state is
    # not consulted, since this process is running on it.
    # With no agent of its own (control-only) this machine runs nothing, so it
    # never counts, whatever a stale control row from an earlier run says.
    control_counts = config.control_agent_enabled and (
        control is None
        or (control.schedulable and not tools.node_facts.is_mac(control.id))
    )
    node_count = len(peers) + (1 if control_counts else 0)
    return {
        "available": node_count >= 2,
        "node_count": node_count,
    }


def _checked_download_on(value: Any) -> str:
    """``models.download_on``: ``control``, ``auto`` or a registered ``node:<id>``."""
    from spark_pulse.tools import download_target

    if value is None:
        # null clears the field back to its default.
        return download_target.MODE_CONTROL
    try:
        mode, node_id = download_target.parse_mode(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if mode == "node":
        known = {
            n.id
            for n in tools.node_registry.admitted_of(tools.node_registry.list_nodes())
        }
        if node_id not in known:
            raise HTTPException(
                status_code=400,
                detail=f"models.download_on names node {node_id!r}, which is not a "
                "registered node; use control, auto or node:<id> of a node on "
                "the Nodes page",
            )
    return f"node:{node_id}" if mode == "node" else mode


def _editable(src: Any) -> dict:
    """The editable settings as ``src`` holds them: the live config, or the
    packaged defaults, through the same properties."""
    return {
        "default_port_range_start": src.default_port_range_start,
        "default_port_range_end": src.default_port_range_end,
        "webui_port": src.webui_port,
        "agent_auto_update": src.agent_auto_update,
        "update_check": src.update_check,
        "self_update": src.self_update,
        "job_retention_days": src.job_retention_days,
        "deploy_ready_timeout_seconds": src.deploy_ready_timeout_seconds,
        "docker_pull_stall_timeout_seconds": src.docker_pull_stall_timeout_seconds,
        "benchmarking_enabled": src.benchmarking_enabled,
        "playground_enabled": src.playground_enabled,
        "assistant_enabled": src.assistant_enabled,
        "assistant_model": src.assistant_model,
        "assistant_approval": src.assistant_approval,
        "assistant_memory": src.assistant_memory,
        "default_engine": src.default_engine,
        "engine_indexes": src.engine_indexes,
        "engine_index_cache_ttl_seconds": src.engine_index_cache_ttl_seconds,
        "engines": src.engines,
        "docker": _docker_block(src),
        "mod": {"network_policy": src.mod_network_policy},
        "models": {
            "download_on": src.models_download_on,
            "replicate_via": src.models_replicate_via,
            "narrow_after_start": src.models_narrow_after_start,
        },
        "memory": {
            "compact_before_launch": src.memory_compact_before_launch,
            "compact_beside_runs": src.memory_compact_beside_runs,
            "check_before_launch": src.memory_check_before_launch,
            "launch_wait_seconds": src.memory_launch_wait_seconds,
            "lazy_nccl_communicators": src.memory_lazy_nccl_communicators,
            "node_tuning": src.memory_node_tuning,
            "stall_event_ms": src.memory_stall_event_ms,
            "guard": src.memory_guard,
        },
        "doctor": {
            "sweep_interval_seconds": src.doctor_sweep_interval_seconds,
        },
    }


def _defaults() -> dict:
    """What the page's editable settings are before anyone changes them.

    Read from the packaged file through the same properties. The two that a
    process's environment can decide are read from the file itself, so a
    variable set here is never reported as the default.
    """
    fresh = type(config).packaged()
    out = _editable(fresh)
    out["agent_auto_update"] = bool(fresh._data.get("agent_auto_update", True))
    out["update_check"] = bool(fresh._data.get("update_check", True))
    out["self_update"] = bool(fresh._data.get("self_update", True))
    out["benchmarking_enabled"] = bool(fresh._data.get("benchmarking_enabled", False))
    out["playground_enabled"] = bool(fresh._data.get("playground_enabled", True))
    out["assistant_enabled"] = bool(fresh._data.get("assistant_enabled", True))
    for key in (
        "default_engine",
        "engine_indexes",
        "engine_index_cache_ttl_seconds",
        "engines",
        "models",
        "webui_port",
    ):
        out.pop(key, None)
    return out


def _settings_response() -> dict:
    editable = _editable(config)
    defaults = _defaults()
    return {
        **editable,
        # What is stored, not what resolves: an empty host is "the default for
        # this install", and saving another setting must not pin it.
        "image_registry": {"host": str(config.image_registry.get("host") or "")},
        # What each editable setting is before anyone changes it, served from
        # the same properties so the page never keeps a second copy. The
        # registry host's default is where it resolves for this install.
        "defaults": {**defaults, "image_registry": {"host": ""}},
        "env_managed": config.env_managed,
        # The variable that fixes each field it can fix, for the row to name.
        "env_fixed": config.env_fixed,
        "environment": _environment_block(),
        "cluster": _cluster_block(),
    }


def _checked_block(name: str, value: object, allowed: frozenset[str]) -> dict:
    """One nested block, refused rather than half-applied if it is wrong."""
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail=f"'{name}' must be an object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown or non-editable {name} setting(s): {', '.join(unknown)}",
        )
    return dict(value)


@router.get("")
def get_settings():
    """Every setting: the editable ones, the environment block and the derived cluster block."""
    return _settings_response()


@router.put("")
def update_settings(req: dict):
    """Change editable settings; `unset` lists keys to return to their default."""
    reported_only = {
        "env_managed",
        "env_fixed",
        "defaults",
        "environment",
        "cluster",
    }
    unknown = sorted(set(req) - _ALLOWED_SETTING_KEYS - reported_only - {"unset"})
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown or non-editable setting(s): {', '.join(unknown)}",
        )

    incoming = {
        k: v
        for k, v in req.items()
        if v is not None and k not in reported_only and k != "unset"
    }
    unset = _checked_unset(req.get("unset"))

    if "engine_indexes" in incoming and config.engine_indexes_env_managed:
        # The environment decides, so nothing is written either way. The form
        # writes every field it holds, so an unchanged value is the save of
        # something else, not an attempt at this one — compared as the
        # environment's own value is parsed, never normalised further.
        if _as_refs(incoming.pop("engine_indexes")) != config.engine_indexes:
            raise HTTPException(
                status_code=409,
                detail="engine indexes are set by SPARK_PULSE_ENGINE_INDEXES "
                "in this process's environment; change it there",
            )
    if "engine_indexes" in incoming:
        incoming["engine_indexes"] = _checked_engine_indexes(incoming["engine_indexes"])

    if incoming.get("assistant_approval", "risky") not in ASSISTANT_APPROVALS:
        raise HTTPException(
            status_code=400,
            detail="assistant_approval must be one of "
            f"{', '.join(ASSISTANT_APPROVALS)}",
        )
    if not isinstance(incoming.get("assistant_memory", True), bool):
        raise HTTPException(
            status_code=400, detail="assistant_memory must be true or false"
        )
    if "docker" in incoming:
        incoming["docker"] = _checked_block(
            "docker", incoming["docker"], _ALLOWED_DOCKER_KEYS
        )
    if "mod" in incoming:
        block = _checked_block("mod", incoming["mod"], _ALLOWED_MOD_KEYS)
        policy = block.get("network_policy")
        if policy is not None and policy not in _MOD_NETWORK_POLICIES:
            raise HTTPException(
                status_code=400,
                detail="mod.network_policy must be one of "
                f"{', '.join(_MOD_NETWORK_POLICIES)}",
            )
        incoming["mod"] = block
    if "models" in incoming:
        block = _checked_block("models", incoming["models"], _ALLOWED_MODELS_KEYS)
        if "download_on" in block:
            block["download_on"] = _checked_download_on(block["download_on"])
        if "replicate_via" in block:
            # null clears the field back to its default.
            via = "auto" if block["replicate_via"] is None else block["replicate_via"]
            if via not in _REPLICATE_VIA:
                raise HTTPException(
                    status_code=400,
                    detail=f"models.replicate_via must be one of "
                    f"{', '.join(_REPLICATE_VIA)}",
                )
            block["replicate_via"] = via
        if "narrow_after_start" in block:
            # null clears the field back to its default, which is off.
            allowed = block["narrow_after_start"]
            allowed = False if allowed is None else allowed
            if not isinstance(allowed, bool):
                raise HTTPException(
                    status_code=400,
                    detail="models.narrow_after_start must be true or false",
                )
            block["narrow_after_start"] = allowed
        incoming["models"] = block
    if "memory" in incoming:
        block = _checked_block("memory", incoming["memory"], _ALLOWED_MEMORY_KEYS)
        tuning = block.get("node_tuning")
        if "node_tuning" in block:
            if not isinstance(tuning, list) or not all(
                isinstance(i, str) for i in tuning
            ):
                raise HTTPException(
                    status_code=400,
                    detail="memory.node_tuning must be a list of clean-up ids",
                )
            unknown = sorted(set(tuning) - set(TUNING_IDS))
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown node clean-up(s): {', '.join(unknown)}; "
                    f"expected {', '.join(TUNING_IDS)}",
                )
            block["node_tuning"] = [i for i in TUNING_IDS if i in tuning]
        if "launch_wait_seconds" in block:
            wait = block["launch_wait_seconds"]
            if (
                isinstance(wait, bool)
                or not isinstance(wait, int)
                or not 0 <= wait <= 3600
            ):
                raise HTTPException(
                    status_code=400,
                    detail="memory.launch_wait_seconds must be whole seconds "
                    "from 0 to 3600",
                )
        if "stall_event_ms" in block:
            stall = block["stall_event_ms"]
            if (
                isinstance(stall, bool)
                or not isinstance(stall, int)
                or not STALL_EVENT_MS_MIN <= stall <= STALL_EVENT_MS_MAX
            ):
                raise HTTPException(
                    status_code=400,
                    detail="memory.stall_event_ms must be whole milliseconds "
                    f"from {STALL_EVENT_MS_MIN} to {STALL_EVENT_MS_MAX}",
                )
        if "guard" in block and block["guard"] not in MEMORY_GUARD_MODES:
            raise HTTPException(
                status_code=400,
                detail="memory.guard must be one of "
                f"{', '.join(MEMORY_GUARD_MODES)}",
            )
        wrong = sorted(
            k
            for k, v in block.items()
            if k
            not in ("node_tuning", "launch_wait_seconds", "stall_event_ms", "guard")
            and not isinstance(v, bool)
        )
        if wrong:
            raise HTTPException(
                status_code=400,
                detail=f"memory setting(s) must be true or false: {', '.join(wrong)}",
            )
        incoming["memory"] = block

    if "doctor" in incoming:
        block = _checked_block("doctor", incoming["doctor"], _ALLOWED_DOCTOR_KEYS)
        if "sweep_interval_seconds" in block:
            every = block["sweep_interval_seconds"]
            if (
                isinstance(every, bool)
                or not isinstance(every, int)
                or not (every == 0 or SWEEP_INTERVAL_MIN <= every <= SWEEP_INTERVAL_MAX)
            ):
                raise HTTPException(
                    status_code=400,
                    detail="doctor.sweep_interval_seconds must be 0 (off) or whole "
                    f"seconds from {SWEEP_INTERVAL_MIN} to {SWEEP_INTERVAL_MAX}",
                )
        incoming["doctor"] = block

    if "image_registry" in incoming:
        block = _checked_block(
            "image_registry", incoming["image_registry"], _ALLOWED_IMAGE_REGISTRY_KEYS
        )
        if "host" in block:
            host = _checked_registry_host(block["host"])
            if host:
                block = {"host": host}
            else:
                block = {}
                unset.append("image_registry.host")
        incoming["image_registry"] = block

    _check_merged(incoming, {b: incoming[b] for b in _NESTED if b in incoming}, unset)

    host_before = tools.registry.resolve_host() if "image_registry" in incoming else ""
    before = tools.outbound.current_probe()
    # Nested blocks are written leaf by leaf onto what is stored; only
    # whole top-level settings (and lists) are replaced.
    blocks = {b: incoming.pop(b) for b in _NESTED if b in incoming}
    config.apply(incoming, blocks, unset)
    if host_before and tools.registry.resolve_host() != host_before:
        # The registry moves in the background: stopping one and starting
        # another pulls an image and can take a while, and the PUT is a form save.
        threading.Thread(
            target=tools.registry.converge,
            args=(host_before,),
            name="registry-converge",
            daemon=True,
        ).start()
    # A setting that newly reads (or stops reading) a node's reachability
    # starts or stops the checks on connected agents, with no reconnect.
    tools.outbound.apply_in_background(before, tools.outbound.current_probe())
    # Engine settings feed the registry; drop it so the next call rebuilds.
    if any(k.startswith(("engine", "default_engine")) for k in req):
        reset_registry()
    return _settings_response()


_NESTED = {
    "docker": _ALLOWED_DOCKER_KEYS,
    "mod": _ALLOWED_MOD_KEYS,
    "models": _ALLOWED_MODELS_KEYS,
    "memory": _ALLOWED_MEMORY_KEYS,
    "doctor": _ALLOWED_DOCTOR_KEYS,
    "image_registry": _ALLOWED_IMAGE_REGISTRY_KEYS,
}


def _number(value: Any) -> float | None:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else None
    )


def _check_merged(top: dict, blocks: dict[str, dict], unset: list[str]) -> None:
    """Refuse a request whose result would contradict itself.

    The page sends single leaves, so a pair that must agree (the end of a port
    range after its start, a swap limit that includes the memory limit) is
    judged on the merged values: what the request gives, else what is stored
    (the packaged default for a key it unsets). Only a pair the request touches
    is judged, so an install already holding an odd value can still save
    something else.
    """
    both = sorted(
        path
        for path in set(unset)
        if path.partition(".")[2] in blocks.get(path.partition(".")[0], {})
    )
    if both:
        raise HTTPException(
            status_code=400,
            detail=f"{', '.join(both)} is both set and unset in one request",
        )
    packaged = type(config).packaged()

    def merged(block: str, key: str, attr: str) -> Any:
        if f"{block}.{key}" in unset:
            return getattr(packaged, attr)
        if key in blocks.get(block, {}):
            return blocks[block][key]
        return getattr(config, attr)

    if "default_port_range_start" in top or "default_port_range_end" in top:
        start = _number(
            top.get("default_port_range_start", config.default_port_range_start)
        )
        end = _number(top.get("default_port_range_end", config.default_port_range_end))
        if start is not None and end is not None and start >= end:
            field = (
                "default_port_range_end"
                if "default_port_range_end" in top
                else "default_port_range_start"
            )
            raise HTTPException(
                status_code=400,
                detail=f"{field}: the port range must start below where it ends "
                f"({int(start)} to {int(end)})",
            )
    touched = {"docker.memory_limit_gb", "docker.memory_swap_limit_gb"}
    if touched & set(unset) or any(
        k in blocks.get("docker", {})
        for k in ("memory_limit_gb", "memory_swap_limit_gb")
    ):
        limit = _number(merged("docker", "memory_limit_gb", "docker_memory_limit_gb"))
        swap = _number(
            merged("docker", "memory_swap_limit_gb", "docker_memory_swap_limit_gb")
        )
        if limit is not None and swap is not None and swap < limit:
            raise HTTPException(
                status_code=400,
                detail="docker.memory_swap_limit_gb: the memory and swap limit "
                f"includes the memory limit, so it cannot be under it "
                f"({swap:g} against {limit:g})",
            )


def _checked_unset(value: Any) -> list[str]:
    """``unset``: ``"block.key"`` paths whose stored value is removed.

    A removed key is not written as anything: the packaged default (or, for a
    docker limit, the engine's own profile) applies again. ``null`` cannot say
    this because it already is a value for some keys (no limit).
    """
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(
            status_code=400, detail="unset must be a list of 'block.key' paths"
        )
    for path in value:
        block, _, key = path.partition(".")
        if key not in _NESTED.get(block, ()):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot unset '{path}': not an editable nested setting",
            )
    return list(dict.fromkeys(value))


def _as_refs(value: Any) -> list[str]:
    """``engine_indexes`` as a list of trimmed, non-empty references."""
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(
            status_code=400, detail="engine_indexes must be a list of references"
        )
    return [v.strip() for v in value if v.strip()]


def _checked_engine_indexes(value: Any) -> list[str]:
    """A list of references, at least one: with no index there are no engines."""
    refs = list(dict.fromkeys(_as_refs(value)))
    if not refs:
        raise HTTPException(
            status_code=400,
            detail="at least one engine index is needed: the indexes are where "
            "every engine comes from",
        )
    return refs


@router.get("/secrets")
def get_secrets():
    """Return masked secret values — never exposes the raw token."""
    return {"hf_token": config.hf_token_masked()}


@router.put("/secrets")
def save_secrets(req: dict):
    """Persist one or more secrets to the local secrets file (chmod 600)."""
    for key, value in req.items():
        if key not in _ALLOWED_SECRET_KEYS:
            raise HTTPException(status_code=400, detail=f"Unknown secret key: {key}")
        token = str(value).strip()
        if not token:
            config.delete_secret(key)
        else:
            config.save_secret(key, token)
    return {"hf_token": config.hf_token_masked()}


@router.delete("/secrets/{key}")
def delete_secret(key: str):
    """Remove one secret."""
    if key not in _ALLOWED_SECRET_KEYS:
        raise HTTPException(status_code=400, detail=f"Unknown secret key: {key}")
    config.delete_secret(key)
    return {"deleted": key}
