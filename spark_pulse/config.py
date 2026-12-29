"""Application configuration."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from spark_pulse import cluster as cluster_mod
from spark_pulse import config_store

_CONFIG_PATH = Path(__file__).resolve().parent / "config.yaml"
_SECRETS_PATH = Path.home() / ".config" / "spark-pulse" / "secrets.json"
_SETTINGS_PATH = Path.home() / ".config" / "spark-pulse" / "settings.json"

#: ``memory.stall_event_ms`` (#256): the default and the range the settings
#: page and the validation share.
STALL_EVENT_MS_DEFAULT = 500
STALL_EVENT_MS_MIN = 100
STALL_EVENT_MS_MAX = 60_000

#: ``memory.guard``: what a node's agent does when memory runs short.
MEMORY_GUARD_MODES = ("off", "warn", "stop")
MEMORY_GUARD_DEFAULT = "warn"

#: ``assistant_approval``: when the assistant asks before a change.
ASSISTANT_APPROVALS = ("risky", "every")

#: The health sweep's interval (#271): seconds, 0 is off. A sweep is one probe
#: per node, so under a minute is never useful and over a day is not a sweep.
SWEEP_INTERVAL_DEFAULT = 600
SWEEP_INTERVAL_MIN = 60
SWEEP_INTERVAL_MAX = 86_400

# Fields that can be overridden by environment variables.
# key = settings field name, value = env var name
_ENV_MAP: dict[str, str] = {
    "webui_port": "WEBUI_PORT",
}


# Fields whose property reads an environment variable of its own. Together with
# `_ENV_MAP` this is every editable field the environment can decide.
_ENV_FIELD_VARS: dict[str, str] = {
    "agent_auto_update": "SPARK_PULSE_AGENT_AUTO_UPDATE",
    "update_check": "SPARK_PULSE_UPDATE_CHECK",
    "self_update": "SPARK_PULSE_SELF_UPDATE",
    "benchmarking_enabled": "SPARK_PULSE_BENCHMARKING_ENABLED",
    "playground_enabled": "SPARK_PULSE_PLAYGROUND_ENABLED",
    "assistant_enabled": "SPARK_PULSE_ASSISTANT_ENABLED",
}


#: What a model source may name as its token: ``hf_token``, or a stored secret
#: named as a token. The value goes to an endpoint the same request chose, so it
#: is never any other stored secret.
_TOKEN_SECRET = re.compile(r"[A-Za-z0-9_-]{0,64}token")


def _https_host(url: str) -> str:
    """The host of an ``https`` URL on its default port, or ``""``."""
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.port in (None, 443):
            return (parts.hostname or "").lower()
    except ValueError:
        pass
    return ""


def source_token_problem(secret: str, endpoint: str) -> str:
    """Why a model source may not send the secret ``secret`` to ``endpoint``, or
    ``""``. The Hugging Face token goes to the Hub, and to the endpoint the
    operator set in ``HF_ENDPOINT``; a mirror takes a token of its own."""
    if not secret:
        return ""
    if _TOKEN_SECRET.fullmatch(secret) is None:
        return (
            "token_secret must be hf_token or a stored secret whose name ends "
            "in 'token'"
        )
    if secret != "hf_token" or not endpoint:
        return ""
    operator = os.environ.get("HF_ENDPOINT", "").rstrip("/")
    if endpoint.rstrip("/") == operator or _https_host(endpoint) == "huggingface.co":
        return ""
    return (
        "hf_token is only sent to https://huggingface.co or the HF_ENDPOINT this "
        "server was started with; store a token for this endpoint under another "
        "name ending in 'token'"
    )


def _load_secrets() -> dict:
    if not _SECRETS_PATH.exists():
        return {}
    try:
        with open(_SECRETS_PATH) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _save_secrets(data: dict) -> None:
    # Deferred import: ``spark_pulse.tools`` imports this module, so pulling the
    # helper in at module scope would be circular. Config writes still go
    # through the same durable path as deployment state.
    from spark_pulse.tools.atomic_json import write_json_atomic

    write_json_atomic(_SECRETS_PATH, data, mode=0o600, indent=None, private_dir=True)


def _load_user_settings() -> dict:
    if not _SETTINGS_PATH.exists():
        return {}
    try:
        with open(_SETTINGS_PATH) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _save_user_settings(data: dict) -> None:
    from spark_pulse.tools.atomic_json import write_json_atomic  # see _save_secrets

    # 0600, not the default 0644: ``oidc_client_secret`` is read from this file
    # (see the property below), so it is a secrets file whenever OIDC is
    # configured through settings rather than through secrets.json.
    write_json_atomic(_SETTINGS_PATH, data, mode=0o600, indent=2, private_dir=True)


_UNREAD = object()


#: Never swallowed as a transient database error.
_FATAL = (
    cluster_mod.ClusterKeyError,
    config_store.ConfigImportError,
)


def _is_db_store(store: Any) -> bool:
    return isinstance(store, config_store.DbConfigStore)


class ControlAgentError(ValueError):
    """``control_plane.agent`` holds a spelling that is neither auto nor off."""


def parse_control_agent(raw: Any) -> str:
    """``auto`` or ``off`` from a raw env or settings value: the one parser.

    Missing or blank is ``auto``; YAML 1.1 reads a bare ``off`` as the boolean
    false, so a bool is a bool. Anything else fails closed with
    :class:`ControlAgentError`: a typo for ``off`` silently reading as ``auto``
    would start an agent and a control row on a machine meant to have none.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "auto"
    if isinstance(raw, bool):
        return "auto" if raw else "off"
    value = str(raw).strip().lower()
    if value in ("off", "false", "0", "no", "disabled", "control-only"):
        return "off"
    if value in ("auto", "on", "true", "yes", "1"):
        return "auto"
    raise ControlAgentError(
        f"control_plane.agent / SPARK_PULSE_CONTROL_AGENT is {raw!r}, which is "
        "not recognised; use auto (on, true, yes, 1) or off (false, no, 0, "
        "disabled, control-only)"
    )


NESTED_BLOCKS = ("docker", "memory", "mod", "doctor", "models", "image_registry")


class HaConfigError(ValueError):
    """The configuration cannot run as one of several control planes (#284)."""


class _Config:
    """Loads settings from config.yaml with .env overrides."""

    def __init__(self):
        self._raw: dict = {}
        self._env_managed: set[str] = set()
        self._stored_version: object = _UNREAD
        self._checked_at = 0.0
        self._loading = False
        self._key_fault_logged = False
        self._lock = threading.RLock()
        # The files first, always: the database URL itself may be written in
        # settings.json, so the shared row can only be read after this.
        self._load(shared=False)

    @property
    def _data(self) -> dict:
        """The merged settings, refreshed when another replica changed them.

        Outside HA mode this is the dict loaded at start, as ever. In HA mode
        the shared settings row carries a version (#292); it is looked at most
        once a second, and a change reloads the layers, so a replica sees what
        the leader (or any replica) wrote on its next read.
        """
        now = time.monotonic()
        if not self._loading and now - self._checked_at >= config_store.REFRESH_SECONDS:
            self._checked_at = now
            self._refresh()
        return self._raw

    @_data.setter
    def _data(self, value: dict) -> None:
        self._previous = self._raw
        self._raw = value

    @_data.deleter
    def _data(self) -> None:
        # What `patch.object(config, "_data", ...)` calls on exit: put back
        # what the assignment replaced.
        self._raw = getattr(self, "_previous", self._raw)

    def _refresh(self) -> None:
        self._loading = True  # the HA check reads the database URL, i.e. us
        try:
            try:
                store = config_store.store()
                if store is config_store.FILES:
                    return
                version = store.version()
            except (cluster_mod.SealError, config_store.ConfigImportError):
                # A wrong key or a bad import never serves stale settings.
                raise
            except cluster_mod.ClusterKeyError as exc:
                # The key *file* is missing, unreadable or malformed. This runs
                # on every config read, so raising here would take the whole
                # control plane down for a fault that is not in the settings
                # themselves. Keep serving what is loaded and say so once; the
                # startup check (assert_ha_config) and every sealed write still
                # refuse, which is where a vanished key has to stop a replica.
                if not self._key_fault_logged:
                    self._key_fault_logged = True
                    logging.getLogger(__name__).error(
                        "the cluster key is unusable; serving the settings "
                        "already loaded: %s",
                        exc,
                    )
                return
            except Exception:  # an unreachable database keeps what is loaded
                return
        finally:
            self._loading = False
        self._key_fault_logged = False
        if version != self._stored_version:
            self._load()

    def _load(self, shared: bool = True):
        # 1. Package defaults (config.yaml — overwritten on each deploy)
        if _CONFIG_PATH.exists():
            with open(_CONFIG_PATH) as f:
                data = yaml.safe_load(f) or {}
        else:
            data = {}

        packaged_blocks = {
            b: dict(data[b]) for b in NESTED_BLOCKS if isinstance(data.get(b), dict)
        }

        # 2. User overrides (persistent across deploys): the files, or the
        # shared database row in HA mode. Built locally, swapped in below.
        version: object = self._stored_version
        self._loading = True
        try:
            store = config_store.store() if shared else config_store.FILES
            try:
                # One snapshot gives both, so the version can never be newer
                # than the settings it is recorded beside.
                version, loaded = store.load_versioned()
                data.update(loaded)
                if _is_db_store(store):
                    # What is per replica stays in this replica's own file.
                    local = config_store.FILES.load_settings()
                    data.update(
                        {k: local[k] for k in config_store.LOCAL_KEYS if k in local}
                    )
            except _FATAL:
                raise
            except Exception:
                if not _is_db_store(store):
                    raise
                # The database is unreachable at this read: keep what we had.
                logging.getLogger(__name__).exception("could not read shared settings")
                if self._raw:
                    return
        finally:
            self._loading = False

        # A stored block is written leaf by leaf, so what it does not name is
        # still the packaged value, never absent.
        for name, base in packaged_blocks.items():
            if isinstance(data.get(name), dict) and data[name] is not base:
                data[name] = {**base, **data[name]}

        # 3. Env var overrides (highest priority — mark as externally managed)
        env_managed: set[str] = set()
        for field, env_var in _ENV_MAP.items():
            val = os.getenv(env_var)
            if val is not None:
                data[field] = int(val) if field == "webui_port" else val
                env_managed.add(field)
        with self._lock:
            self._raw = data
            self._env_managed = env_managed
            self._stored_version = version

    @property
    def env_managed(self) -> list[str]:
        return sorted(self._env_managed)

    @property
    def env_fixed(self) -> dict[str, str]:
        """Each editable field this process's environment is deciding, and the
        variable that does. A saved value changes nothing while one is set, so
        the page shows the variable instead of a control."""
        fixed = {
            field: var for field, var in _ENV_MAP.items() if field in self._env_managed
        }
        for field, var in _ENV_FIELD_VARS.items():
            if os.environ.get(var) is not None:
                fixed[field] = var
        return fixed

    @classmethod
    def packaged(cls) -> "_Config":
        """What the install holds before anyone changes anything.

        The packaged ``config.yaml`` read through the same properties as the
        live settings, so a default is whatever the code would use, never a
        second copy of it. No file, database or environment is consulted: it is
        the answer to "what does reset to default mean".
        """
        fresh = cls.__new__(cls)
        data: dict = {}
        if _CONFIG_PATH.exists():
            with open(_CONFIG_PATH) as f:
                data = yaml.safe_load(f) or {}
        fresh._raw = data
        fresh._env_managed = set()
        fresh._stored_version = _UNREAD
        # Never due for a refresh: there is nothing to refresh from.
        fresh._checked_at = float("inf")
        fresh._loading = False
        fresh._key_fault_logged = False
        fresh._lock = threading.RLock()
        return fresh

    @property
    def default_port_range_start(self) -> int:
        return int(self._data.get("default_port_range_start", 9000))

    @property
    def default_port_range_end(self) -> int:
        return int(self._data.get("default_port_range_end", 9100))

    @property
    def webui_port(self) -> int:
        return int(self._data.get("webui_port", 8100))

    @property
    def database_url(self) -> str:
        """Where structured state lives. Empty means the SQLite default.

        A SQLAlchemy URL, so the scale case — one control plane becoming
        several that need shared state — is
        ``postgresql+psycopg://user@host/spark_pulse`` here and nothing else
        anywhere. ``SPARK_PULSE_DATABASE_URL`` overrides it, which is how a
        systemd unit or a test points the process somewhere private.
        """
        return str(self._data.get("database_url", ""))

    @property
    def external_url(self) -> str:
        """The address browsers reach this control plane at, if it is fixed.

        Empty — the default — means "work it out from the request", which is
        what the OIDC flow did unconditionally: it built ``redirect_uri`` from
        ``request.url``, and ``request.url``'s host comes from the ``Host``
        header, which the client sends. An attacker who can set that header
        chooses the ``redirect_uri`` this server hands the identity provider,
        and an provider with a loose redirect allowlist will then send the
        authorization code somewhere else.

        Setting this pins the value instead. It is a deployment fact — only
        the operator knows whether there is a proxy in front and what name it
        answers to — so it is configuration rather than a guess, and leaving
        it unset keeps exactly the previous behaviour.
        """
        return str(self._data.get("external_url", "")).rstrip("/")

    @property
    def cors_allowed_origins(self) -> list[str]:
        """Browser origins allowed to call this API cross-origin.

        Never ``*``. Starlette reflects the request's own ``Origin`` back when
        the wildcard is combined with ``allow_credentials``, which turns every
        page the operator visits into a client of this control plane — able to
        read deployments and to write settings, and able to *read the answers*.

        The default is the port the SPA is served on; in simulation (the dev
        server) also the Vite ports that proxy to it.
        ``cors_allowed_origins`` in settings.json replaces the list for anyone
        serving the UI from somewhere else.
        """
        configured = self._data.get("cors_allowed_origins")
        if isinstance(configured, list) and configured:
            return [str(origin).rstrip("/") for origin in configured if origin]
        port = self.webui_port
        origins = [
            f"http://localhost:{port}",
            f"http://127.0.0.1:{port}",
        ]
        if os.environ.get("SIMULATION_MODE", "0") == "1":
            # The dev server (`scripts/run-dev-server.sh`, simulation) proxies
            # /api to the backend, so the browser's Origin is Vite's. A real
            # install does not trust another program's port on this machine.
            origins += [
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "http://localhost:5173",
                "http://127.0.0.1:5173",
            ]
        # De-duplicated but order-preserving: the webui port may be 3000.
        return list(dict.fromkeys(origins))

    @property
    def image_registry(self) -> dict:
        """Control-node image registry settings.

        Read-only here; :mod:`spark_pulse.tools.registry` applies the defaults
        and validates the mode.
        """
        value = self._data.get("image_registry")
        return dict(value) if isinstance(value, dict) else {}

    @property
    def agent_auto_update(self) -> bool:
        """Whether the control plane keeps node agents on the version it ships.

        On by default: a peer whose running binary is not the one this control
        plane packages is updated over its own stream, so a fleet does not
        drift behind the control plane after an upgrade. An operator who wants
        to pin versions turns it off. Env ``SPARK_PULSE_AGENT_AUTO_UPDATE``
        overrides settings.json; the control node is never a target.
        """
        import os

        env = os.environ.get("SPARK_PULSE_AGENT_AUTO_UPDATE")
        if env is not None:
            return env.strip().lower() in ("1", "true", "yes", "on")
        return bool(self._data.get("agent_auto_update", True))

    @property
    def update_check(self) -> bool:
        """Whether the control plane asks PyPI if a newer release is out.

        On by default: the console marks the version in its corner when one
        is. Off, no request is made at all, which is what a closed network
        wants. Env ``SPARK_PULSE_UPDATE_CHECK`` overrides settings.json.
        """
        import os

        env = os.environ.get("SPARK_PULSE_UPDATE_CHECK")
        if env is not None:
            return env.strip().lower() in ("1", "true", "yes", "on")
        return bool(self._data.get("update_check", True))

    @property
    def self_update(self) -> bool:
        """Whether the control plane may upgrade itself (#643).

        On by default: the console's release dialog and ``spark-pulse upgrade``
        install the newest release from PyPI and restart. Off, both refuse and
        the upgrade guide's commands are the way. Env
        ``SPARK_PULSE_SELF_UPDATE`` overrides settings.json.
        """
        import os

        env = os.environ.get("SPARK_PULSE_SELF_UPDATE")
        if env is not None:
            return env.strip().lower() in ("1", "true", "yes", "on")
        return bool(self._data.get("self_update", True))

    @property
    def control_agent(self) -> str:
        """``auto`` or ``off``: whether this process runs an agent for its own machine.

        ``auto`` (the default) starts one and registers a control node, as it
        always has. ``off`` is a control-only deployment: the listeners come
        up, no local agent runs and no control row is created, so the machine
        needs no GPU, Docker or NVIDIA stack and every node is an agent-only
        peer. Env ``SPARK_PULSE_CONTROL_AGENT`` overrides settings.json
        (``control_plane.agent``). ``off``/``false``/``0``/``no``/``disabled``/
        ``control-only`` (and the boolean false) read as ``off``, an empty value as
        unset; ``auto``/``on``/``true``/``yes``/``1`` as ``auto``; anything
        else fails closed (``ControlAgentError``) at startup and install.
        Reported by ``/api/settings``, never editable there.
        """
        raw: Any = os.environ.get("SPARK_PULSE_CONTROL_AGENT")
        if raw is None or not raw.strip():  # empty is unset
            block = self._data.get("control_plane")
            raw = block.get("agent") if isinstance(block, dict) else None
        return parse_control_agent(raw)

    @property
    def advertise_url(self) -> str:
        """The address other replicas and agents reach this process at (#284).

        ``control_plane.advertise_url`` / ``SPARK_PULSE_ADVERTISE_URL`` (the
        environment wins). It is written into the leader lease, which is what
        a standby proxies to (#285). In HA mode it must be ``https://``: the
        operator terminates TLS, and a replica-to-replica hop is never plain.
        """
        raw: Any = os.environ.get("SPARK_PULSE_ADVERTISE_URL")
        if raw is None or not raw.strip():
            block = self._data.get("control_plane")
            raw = block.get("advertise_url") if isinstance(block, dict) else None
        return str(raw or "").strip().rstrip("/")

    @property
    def control_agent_enabled(self) -> bool:
        """Whether this machine runs an agent of its own (``control_agent`` is not ``off``)."""
        return self.control_agent != "off"

    @property
    def job_retention_days(self) -> int:
        return int(self._data.get("job_retention_days", 7))

    @property
    def deploy_ready_timeout_seconds(self) -> int:
        return int(self._data.get("deploy_ready_timeout_seconds", 900))

    @property
    def docker_pull_stall_timeout_seconds(self) -> int:
        """Seconds of no pull progress before the pull is failed.

        docker-py sets no timeout on a pull, so without this a registry that
        goes quiet mid-transfer holds a worker thread until the process dies.
        This is a *silence* budget, never a speed limit: a pull moving at a
        trickle resets it on every chunk, and only a transfer that sends
        nothing at all for the whole window is failed. Sized for a slow
        uplink — ten minutes covers the quiet gap between a multi-gigabyte
        layer finishing and its extraction reporting in. Zero disables it.
        """
        return int(self._data.get("docker_pull_stall_timeout_seconds", 600))

    @property
    def thread_pool_size(self) -> int:
        """Worker threads available to sync endpoints and ``run_in_threadpool``.

        AnyIO's default of 40 is invisible until it is exhausted, at which
        point every request queues behind a blocking call with no clue why.
        Set explicitly at startup and logged.
        """
        return max(1, int(self._data.get("thread_pool_size", 40)))

    @property
    def auth_enabled_raw(self) -> str:
        """The configured value as text: the env var, else settings.json."""
        value = os.environ.get("SPARK_PULSE_AUTH_ENABLED")
        if value is None:
            value = self._data.get("auth_enabled")
        return "" if value is None else str(value)

    @property
    def auth_enabled(self) -> bool:
        """Whether sign-in is required.

        Read with the same truthy set as every other flag (``1``, ``true``,
        ``yes``, ``on``). A value that is neither truthy nor falsy counts as
        *on* here, so a typo can never leave the API open; startup refuses it
        by name (``assert_auth_config_complete``).
        """
        return parse_flag(self.auth_enabled_raw) is not False

    @property
    def allowed_hosts(self) -> list[str]:
        """Extra ``Host`` names accepted while sign-in is off.

        Names or IP literals, no port. See ``auth.host_is_allowed``.
        """
        value = self._data.get("allowed_hosts")
        if isinstance(value, str):
            value = [part for part in value.split(",")]
        if not isinstance(value, list):
            return []
        return [str(h).strip().lower() for h in value if str(h).strip()]

    @property
    def auth_allow(self) -> dict:
        """Optional sign-in allowlist: ``subjects``, ``emails``, ``groups``.

        Empty means anyone the identity provider authenticates may sign in.
        """
        raw = self._data.get("auth_allow")
        out: dict[str, list[str]] = {}
        if isinstance(raw, dict):
            for key in ("subjects", "emails", "groups"):
                values = raw.get(key)
                if isinstance(values, str):
                    values = [values]
                if isinstance(values, list):
                    cleaned = [str(v).strip() for v in values if str(v).strip()]
                    if cleaned:
                        out[key] = cleaned
        return out

    @property
    def auth_group_claim(self) -> str:
        """Claim carrying group names (default ``groups``)."""
        return str(self._data.get("auth_group_claim") or "groups")

    @property
    def benchmarking_enabled(self) -> bool:
        return (
            os.environ.get(
                "SPARK_PULSE_BENCHMARKING_ENABLED",
                str(self._data.get("benchmarking_enabled", False)),
            ).lower()
            == "true"
        )

    @property
    def playground_enabled(self) -> bool:
        return (
            os.environ.get(
                "SPARK_PULSE_PLAYGROUND_ENABLED",
                str(self._data.get("playground_enabled", True)),
            ).lower()
            == "true"
        )

    @property
    def assistant_enabled(self) -> bool:
        return (
            os.environ.get(
                "SPARK_PULSE_ASSISTANT_ENABLED",
                str(self._data.get("assistant_enabled", True)),
            ).lower()
            == "true"
        )

    @property
    def assistant_model(self) -> str:
        """The model that answers in the assistant; empty chooses by itself."""
        return str(self._data.get("assistant_model") or "").strip()

    @property
    def assistant_approval(self) -> str:
        """``risky`` asks before what can lose, add or set something; ``every``
        asks before each change. Anything else reads as the stricter one."""
        value = str(self._data.get("assistant_approval") or "risky").strip().lower()
        return "risky" if value == "risky" else "every"

    @property
    def assistant_memory(self) -> bool:
        return bool(self._data.get("assistant_memory", True))

    @property
    def oidc_provider_url(self) -> str:
        return str(self._data.get("oidc_provider_url", ""))

    @property
    def oidc_client_id(self) -> str:
        return str(self._data.get("oidc_client_id", ""))

    @property
    def oidc_client_secret(self) -> str:
        """OIDC client secret — checks settings.json first, then secrets.json."""
        if self._data.get("oidc_client_secret"):
            return str(self._data["oidc_client_secret"])
        secrets = config_store.store().load_secrets()
        return str(secrets.get("oidc_client_secret", ""))

    @property
    def model_sources(self) -> list:
        """Configured model sources (HF hub / mirrors / local paths)."""
        raw = self._data.get("model_sources") or []
        return [dict(s) for s in raw if isinstance(s, dict)]

    @model_sources.setter
    def model_sources(self, value: list) -> None:
        self._data["model_sources"] = value

    @property
    def log_level(self) -> str:
        """How much the process writes to its log: debug, info, warning or
        error. ``SPARK_PULSE_LOG_LEVEL`` wins over the settings file."""
        return str(
            os.environ.get("SPARK_PULSE_LOG_LEVEL")
            or self._data.get("log_level")
            or "info"
        ).lower()

    @property
    def mcp_enabled(self) -> bool:
        return (
            os.environ.get(
                "SPARK_PULSE_MCP_ENABLED", str(self._data.get("mcp_enabled", True))
            ).lower()
            == "true"
        )

    @property
    def mcp_path(self) -> str:
        return str(self._data.get("mcp_path", "/mcp"))

    # ── OCI Registry Settings ──────────────────────────────────────────────

    @property
    def oci_auto_update_enabled(self) -> bool:
        return (
            os.environ.get(
                "OCI_AUTO_UPDATE_ENABLED",
                str(self._data.get("oci_auto_update_enabled", False)),
            ).lower()
            == "true"
        )

    @property
    def oci_auto_update_overwrite_local(self) -> bool:
        return (
            os.environ.get(
                "OCI_AUTO_UPDATE_OVERWRITE_LOCAL",
                str(self._data.get("oci_auto_update_overwrite_local", False)),
            ).lower()
            == "true"
        )

    def oci_auto_update_env(self, field: str) -> str:
        """The environment variable that decides ``field``, or empty. Read when
        asked, as the two properties above do: a saved value changes nothing
        while it is set, so whoever saves one says so instead."""
        name = field.upper()
        return name if name in os.environ else ""

    @property
    def oci_cache_ttl_seconds(self) -> int:
        return int(
            os.environ.get(
                "OCI_CACHE_TTL_SECONDS",
                str(self._data.get("oci_cache_ttl_seconds", 300)),
            )
        )

    @property
    def oci_background_check_interval_seconds(self) -> int:
        return int(
            os.environ.get(
                "OCI_BACKGROUND_CHECK_INTERVAL_SECONDS",
                str(self._data.get("oci_background_check_interval_seconds", 900)),
            )
        )

    # ── Engines ────────────────────────────────────────────────────────────

    @property
    def default_engine(self) -> str:
        return str(
            os.environ.get(
                "SPARK_PULSE_DEFAULT_ENGINE", self._data.get("default_engine", "vllm")
            )
        )

    @property
    def default_engine_indexes(self) -> list[str]:
        """The engine indexes this package ships with, whatever is set now.

        Read from ``config.yaml`` alone, so Settings can offer "use the
        default" after an operator has pointed the control plane elsewhere.
        """
        try:
            with open(_CONFIG_PATH) as f:
                value = (yaml.safe_load(f) or {}).get("engine_indexes") or []
        except (OSError, yaml.YAMLError):
            return []
        if isinstance(value, str):
            value = value.split(",")
        return [str(v).strip() for v in value if str(v).strip()]

    @property
    def engine_indexes_env_managed(self) -> bool:
        """Whether ``SPARK_PULSE_ENGINE_INDEXES`` decides the indexes, which
        makes the setting one nobody can change from Settings."""
        return os.environ.get("SPARK_PULSE_ENGINE_INDEXES") is not None

    @property
    def engine_indexes(self) -> list[str]:
        """OCI references of engine index artifacts, in priority order."""
        raw = os.environ.get("SPARK_PULSE_ENGINE_INDEXES")
        if raw is not None:
            return [r.strip() for r in raw.split(",") if r.strip()]
        value = self._data.get("engine_indexes") or []
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return [str(v) for v in value]

    @property
    def engine_index_cache_ttl_seconds(self) -> int:
        return int(
            os.environ.get(
                "SPARK_PULSE_ENGINE_INDEX_CACHE_TTL_SECONDS",
                str(self._data.get("engine_index_cache_ttl_seconds", 3600)),
            )
        )

    @property
    def engines(self) -> dict:
        value = self._data.get("engines")
        return value if isinstance(value, dict) else {}

    def engine_enabled(self, engine: str) -> bool:
        """Whether *engine* may be selected. Unknown engines default to on."""
        entry = self.engines.get(engine)
        if isinstance(entry, dict):
            return bool(entry.get("enabled", True))
        if isinstance(entry, bool):
            return entry
        return True

    def update(self, **kwargs):
        """Replace whole top-level settings. ``None`` is skipped."""
        self.apply(kwargs)

    def apply(
        self,
        changes: dict | None = None,
        blocks: dict[str, dict] | None = None,
        unset: list[str] | None = None,
    ) -> None:
        """Write settings, nested blocks leaf by leaf, in one locked write.

        ``changes`` replaces whole top-level settings (``None`` skipped, as
        ``update`` always did). ``blocks`` maps a nested block (``docker``, ...)
        to the leaves to write: the stored block is read inside the write and
        only those keys are set on it, so two savers never lose each other's
        keys and keys the form does not know (``devices``, ``cap_add``) stay.
        ``unset`` lists ``"block.key"`` paths to remove from the stored block,
        so the packaged default applies again; a ``None`` leaf stays a value
        (no limit), it never means "remove". Env-managed top-level fields are
        skipped.
        """
        changes = {
            k: v
            for k, v in (changes or {}).items()
            # None values are skipped; env vars take priority and are not
            # overwritten.
            if v is not None and k not in self._env_managed
        }
        blocks = {
            b: dict(v)
            for b, v in (blocks or {}).items()
            if b not in self._env_managed and v
        }
        removals: list[tuple[str, str]] = []
        for path in unset or []:
            block, _, key = path.partition(".")
            if key and block not in self._env_managed:
                removals.append((block, key))
        applied = dict(changes)
        store = config_store.store()
        if _is_db_store(store):
            # What is per replica (database_url) goes to this replica's file.
            local = {k: changes.pop(k) for k in config_store.LOCAL_KEYS if k in changes}
            if local:
                config_store.FILES.modify_settings(lambda user: user.update(local))

        def write(user: dict) -> None:
            user.update(changes)
            for block, leaves in blocks.items():
                stored = user.get(block)
                user[block] = {**(stored if isinstance(stored, dict) else {}), **leaves}
            for block, key in removals:
                stored = user.get(block)
                if isinstance(stored, dict):
                    stored.pop(key, None)
                    if not stored:
                        user.pop(block)

        # In HA mode the store seals every secret-bearing setting itself.
        store.modify_settings(write)
        with self._lock:
            self._raw.update(applied)
            packaged = _Config.packaged()._raw
            for block, leaves in blocks.items():
                now = self._raw.get(block)
                self._raw[block] = {**(now if isinstance(now, dict) else {}), **leaves}
            for block, key in removals:
                now = self._raw.get(block)
                if isinstance(now, dict):
                    base = packaged.get(block)
                    if isinstance(base, dict) and key in base:
                        now[key] = base[key]
                    else:
                        now.pop(key, None)

    # ── Secrets ──────────────────────────────────────────────────────────────

    @property
    def hf_token(self) -> str:
        """HuggingFace token — env var takes priority over secrets file."""
        return os.environ.get(
            "HF_TOKEN", ""
        ) or config_store.store().load_secrets().get("hf_token", "")

    def save_secret(self, key: str, value: str) -> None:
        """Persist a secret to the secrets file with restricted permissions."""
        store = config_store.store()
        store.modify_secrets(lambda data: data.__setitem__(key, value))
        if _is_db_store(store):
            config_store.drop_local_secret(key)

    def delete_secret(self, key: str) -> None:
        """Remove a secret from the secrets file."""
        store = config_store.store()
        store.modify_secrets(lambda data: data.pop(key, None))
        if _is_db_store(store):
            config_store.drop_local_secret(key)

    def get_secret(self, key: str) -> str:
        """Return an arbitrary stored secret (env var takes priority)."""
        env_name = key.upper()
        return os.environ.get(env_name, "") or str(
            config_store.store().load_secrets().get(key, "")
        )

    def stored_secret(self, key: str) -> str:
        """A secret from the store alone, for a key a caller chose: the
        environment holds credentials that are nobody's to name."""
        return str(config_store.store().load_secrets().get(key, "") or "")

    def hf_token_masked(self) -> str:
        """Return a masked representation safe to send to the UI."""
        token = self.hf_token
        if not token:
            return ""
        return "\u2022" * 8 + token[-4:]

    # ── Docker / NCCL ────────────────────────────────────────────────────────

    @property
    def docker_privileged(self) -> bool:
        return bool(self._data.get("docker", {}).get("privileged", True))

    @property
    def docker_memory_limit_gb(self) -> float | None:
        val = self._data.get("docker", {}).get("memory_limit_gb")
        return float(val) if val else None

    @property
    def docker_memory_swap_limit_gb(self) -> float | None:
        val = self._data.get("docker", {}).get("memory_swap_limit_gb")
        return float(val) if val else None

    @property
    def docker_pids_limit(self) -> int:
        return int(self._data.get("docker", {}).get("pids_limit", 4096))

    @property
    def docker_shm_size_gb(self) -> int:
        return int(self._data.get("docker", {}).get("shm_size_gb", 64))

    @property
    def docker_nofile_limit(self) -> int:
        return int(self._data.get("docker", {}).get("nofile_limit", 1048576))

    @property
    def docker_cache_dirs(self) -> list[str]:
        return self._data.get("docker", {}).get(
            "cache_dirs",
            [
                "~/.cache/vllm",
                "~/.cache/flashinfer",
                "~/.triton",
            ],
        )

    @property
    def docker_overrides(self) -> dict:
        """Raw ``docker:`` block — only keys the user actually set.

        The ``docker_*`` accessors always answer with a default, so they cannot
        say whether a value was configured. The native container spec needs
        that distinction to merge config on top of the engine's own profile.
        """
        value = self._data.get("docker")
        return dict(value) if isinstance(value, dict) else {}

    @property
    def docker_keep_entrypoint(self) -> bool:
        return bool(self._data.get("docker", {}).get("keep_entrypoint", False))

    # ── Memory ─────────────────────────────────────────────────────────────

    @property
    def memory_compact_before_launch(self) -> bool:
        """Drop caches and compact memory on each node before a run starts."""
        return bool(self._data.get("memory", {}).get("compact_before_launch", False))

    @property
    def memory_compact_beside_runs(self) -> bool:
        """Tidy a node another run is on when its memory has no unbroken block."""
        return bool(self._data.get("memory", {}).get("compact_beside_runs", False))

    @property
    def memory_check_before_launch(self) -> bool:
        """Re-check each node's free memory after the pull, before the engine."""
        return bool(self._data.get("memory", {}).get("check_before_launch", True))

    @property
    def memory_launch_wait_seconds(self) -> int:
        """How long a launch short of memory waits for it before failing."""
        raw = self._data.get("memory", {}).get("launch_wait_seconds", 90)
        try:
            return max(0, min(int(raw), 3600))
        except (TypeError, ValueError):
            return 90

    @property
    def memory_stall_event_ms(self) -> int:
        """A single reclaim or compaction stall at least this long is an event
        of its own (#256); shorter ones are only counted in the histogram."""
        raw = self._data.get("memory", {}).get("stall_event_ms", STALL_EVENT_MS_DEFAULT)
        try:
            return max(STALL_EVENT_MS_MIN, min(int(raw), STALL_EVENT_MS_MAX))
        except (TypeError, ValueError):
            return STALL_EVENT_MS_DEFAULT

    @property
    def memory_guard(self) -> str:
        """What every node's memory guard does: ``warn`` (the default) or
        ``off``. An unknown word is the default, never another mode."""
        raw = self._data.get("memory", {}).get("guard", MEMORY_GUARD_DEFAULT)
        return raw if raw in MEMORY_GUARD_MODES else MEMORY_GUARD_DEFAULT

    @property
    def memory_lazy_nccl_communicators(self) -> bool:
        """Hand multi-node ranks ``TORCH_DIST_USE_NCCL2=0`` (torch 2.16+)."""
        return bool(self._data.get("memory", {}).get("lazy_nccl_communicators", False))

    @property
    def memory_node_tuning(self) -> list[str]:
        """The node clean-ups the doctor looks at, by id. None by default.

        Choosing one is "check this on every node", never "do this": the
        doctor changes a node only when an operator names one on that node.
        Anything that is not a known id is dropped, so a settings file written
        by hand cannot make the doctor ask a node for something it has no
        command for.
        """
        from spark_pulse.agent.node_tuning import TUNING_IDS

        raw = self._data.get("memory", {}).get("node_tuning", [])
        if not isinstance(raw, list):
            return []
        return [i for i in TUNING_IDS if i in raw]

    # ── Doctor ─────────────────────────────────────────────────────────────

    @property
    def doctor_sweep_interval_seconds(self) -> int:
        """How often the health sweep asks every node for its light checks;
        0 is off. A value outside the bounds reads as the default."""
        block = self._data.get("doctor")
        raw = block.get("sweep_interval_seconds") if isinstance(block, dict) else None
        if raw is None:
            return SWEEP_INTERVAL_DEFAULT
        try:
            every = int(raw)
        except (TypeError, ValueError):
            return SWEEP_INTERVAL_DEFAULT
        if every == 0 or SWEEP_INTERVAL_MIN <= every <= SWEEP_INTERVAL_MAX:
            return every
        return SWEEP_INTERVAL_DEFAULT

    # ── Model Settings ─────────────────────────────────────────────────────

    @property
    def models_download_on(self) -> str:
        """Where a model download runs: ``control``, ``auto`` or ``node:<id>``.

        ``control`` is the default, so a control plane that never chose reads
        no node's reachability (``outbound._in_use``). ``auto`` is the control
        node when it has an agent and room; failing that, for a run across
        several nodes, each node that lacks the model downloads its own copy,
        and for a single node the deploy's rank-0 node, else the node with the
        most free disk that reaches the Hub (``tools/download_target.py``). A
        pinned ``node:<id>`` is a default, not a cage: nodes of the run it is
        not among, and that lack the model, download for themselves. A value that
        is none of the three reads as ``control``, the default, so a settings
        file written by hand cannot make a download refuse to start.
        """
        from spark_pulse.tools.download_target import parse_mode

        block = self._data.get("models")
        raw = block.get("download_on") if isinstance(block, dict) else None
        try:
            parse_mode(raw if raw is not None else "control")
        except ValueError:
            return "control"
        return str(raw if raw is not None else "control").strip()

    @property
    def models_replicate_via(self) -> str:
        """How a model reaches a node from another: ``auto``, ``rsync`` or ``pull``.

        ``auto`` (the default) pulls through the two agents when both have the
        ``peer_pull`` capability and falls back to rsync over SSH, saying so,
        when one does not; ``rsync`` is always SSH; ``pull`` is always the
        agents and reports its failure rather than falling back. A value that
        is none of them reads as ``auto``.
        """
        block = self._data.get("models")
        raw = block.get("replicate_via") if isinstance(block, dict) else None
        text = str(raw if raw is not None else "auto").strip().lower()
        return text if text in ("auto", "rsync", "pull") else "auto"

    @property
    def models_narrow_after_start(self) -> bool:
        """Whether a recipe's ``keep_after_start`` may delete files of its model.

        Off by default. A recipe can arrive from a collection that updates
        itself, so what it says may be deleted is not the operator's word; this
        switch is. Only ``true`` reads as on: absent, or anything else written
        by hand, is off, because the careful reading of an unclear answer to
        "may files be deleted" is no.
        """
        block = self._data.get("models")
        raw = block.get("narrow_after_start") if isinstance(block, dict) else None
        return raw is True

    # ── Mod Settings ───────────────────────────────────────────────────────

    @property
    def mod_network_policy(self) -> str:
        """Get mod network access policy: allow, warn, or deny."""
        return str(self._data.get("mod", {}).get("network_policy", "warn"))


config = _Config()


# ── Startup safety guards ────────────────────────────────────────────────────
#
# Two facts about this control plane make an unguarded start dangerous:
#
#   * With ``auth_enabled`` false — the default — the API answers *every*
#     caller. The "browser is the boundary" model (CORS + the CSRF origin
#     check) only constrains cross-site *browser* requests; a non-browser
#     client (curl, a script) sends no ``Origin`` and is allowed through by
#     design. So the only thing keeping the whole mutating API off the network
#     is that the socket is bound to loopback.
#
#   * Auth can be turned on but left half-configured (a fumbled provider URL or
#     client secret). ``_oidc_configured()`` then reports "not configured" and
#     the middleware used to pass every request through — auth failing *open*.
#
# These guards turn both into a refuse-to-start with an actionable message,
# checked once in the app factory (``create_app``), which every launch path
# constructs the app through. The auth guard reads config, so it holds on
# every path. The bind guard is weaker by nature: the socket is uvicorn's, and
# the ASGI app cannot see it, so the guard judges only the address a launcher
# reports in ``SPARK_PULSE_BIND_HOST`` (the CLI and the systemd unit set it
# from ``--host``). A bare ``uvicorn --host 0.0.0.0`` run without that env var
# is therefore NOT caught — its bind is invisible here; the default 127.0.0.1
# and the CLI/service paths are what the guard actually protects.

#: Env var carrying the address uvicorn was told to bind. The socket is a
#: uvicorn concern the ASGI app cannot introspect, so the launcher states it
#: here; ``cli.py`` sets it from ``--host`` before exec'ing uvicorn. Unset is
#: treated as loopback, matching the CLI/service default bind of 127.0.0.1.
BIND_HOST_ENV = "SPARK_PULSE_BIND_HOST"

#: Opt-out for an operator who really does want a non-loopback bind with auth
#: off (e.g. behind a separate authenticating proxy or on a trusted, isolated
#: network). Deliberately explicit: the default posture is to refuse.
ALLOW_INSECURE_BIND_ENV = "SPARK_PULSE_ALLOW_INSECURE_BIND"

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"", "0", "false", "no", "off"}


def parse_flag(value: str | None) -> bool | None:
    """``True``/``False`` for a recognised flag value, ``None`` for any other."""
    text = (value or "").strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return None


class InsecureBindError(RuntimeError):
    """A non-loopback bind was requested while authentication is off."""


class AuthConfigError(RuntimeError):
    """``auth_enabled`` is true but the OIDC configuration is incomplete."""


def bind_is_loopback(host: str | None) -> bool:
    """Whether ``host`` keeps the socket on this machine only.

    Empty / unset and ``localhost`` count as loopback (the safe default). A
    literal address is classified by its own rules, so ``127.0.0.1``/``::1``
    are loopback and ``0.0.0.0``/``::`` (all interfaces) are not. A name we
    cannot resolve to an address is treated as *non*-loopback — a bind we
    cannot prove is local is assumed exposed.
    """
    value = (host or "").strip()
    if value == "" or value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUTHY


def assert_auth_config_complete() -> None:
    """Refuse to start with authentication turned on but not fully configured.

    ``auth_enabled`` true with a missing provider URL, client id or client
    secret is the fail-*open* case: ``_oidc_configured()`` reports false and
    nothing would enforce auth. Fail closed instead — an operator who asked
    for auth and fumbled the config gets told, not a silently public API.
    """
    if parse_flag(config.auth_enabled_raw) is None:
        raise AuthConfigError(
            f"auth_enabled is {config.auth_enabled_raw!r}, which is not a "
            "recognised value. Use true/false (also 1, yes, on, 0, no, off). "
            "Refusing to start rather than guess whether sign-in is wanted."
        )
    if not config.auth_enabled:
        return
    missing = [
        name
        for name, value in (
            ("oidc_provider_url", config.oidc_provider_url),
            ("oidc_client_id", config.oidc_client_id),
            ("oidc_client_secret", config.oidc_client_secret),
        )
        if not value
    ]
    if missing:
        raise AuthConfigError(
            "auth_enabled is true but OIDC is not fully configured "
            f"(missing: {', '.join(missing)}). Refusing to start rather than "
            "serve every request unauthenticated. Set the missing values in "
            "~/.config/spark-pulse/settings.json (client secret in secrets.json) "
            "or set auth_enabled to false to run open on loopback."
        )


def bind_refusal(host: str | None, *, auth_enabled: bool, allow_insecure: str | None):
    """Why the service would refuse to start on ``host``, or ``None``.

    The one rule: a non-loopback bind with sign-in off is refused unless
    ``SPARK_PULSE_ALLOW_INSECURE_BIND`` is truthy. It takes the facts as
    arguments so the installer can ask it about the service as it *will* be
    configured (its merged environment file and settings), not about the
    installing shell.
    """
    if bind_is_loopback(host) or auth_enabled:
        return None
    if _is_truthy(allow_insecure):
        return None
    return (
        f"Refusing to bind {host!r} with authentication disabled: the API "
        "answers unauthenticated callers, so a non-loopback bind exposes every "
        "mutating endpoint to the network. Bind 127.0.0.1 (the default), enable "
        f"auth (auth_enabled / SPARK_PULSE_AUTH_ENABLED), or set {ALLOW_INSECURE_BIND_ENV}=1 "
        "to accept the exposure explicitly."
    )


def assert_bind_is_safe(host: str | None = None) -> None:
    """Refuse a non-loopback bind while authentication is disabled.

    ``host`` defaults to the ``SPARK_PULSE_BIND_HOST`` env var (unset →
    loopback). A loopback bind, or any bind once auth is enabled, is fine. A
    non-loopback bind with auth off exposes the whole mutating API to the LAN
    unauthenticated, so it is refused unless the operator sets
    ``SPARK_PULSE_ALLOW_INSECURE_BIND``.
    """
    if host is None:
        host = os.environ.get(BIND_HOST_ENV, "127.0.0.1")
    message = bind_refusal(
        host,
        auth_enabled=config.auth_enabled,
        allow_insecure=os.environ.get(ALLOW_INSECURE_BIND_ENV),
    )
    if message:
        raise InsecureBindError(message)


def assert_ha_config() -> None:
    """Refuse what two replicas cannot do (#284). A no-op outside HA mode."""
    from spark_pulse import cluster

    try:
        config_store.check_ready()
    except (config_store.ConfigImportError, cluster.ClusterKeyError) as exc:
        raise HaConfigError(str(exc)) from exc
    if not cluster.ha_mode():
        return
    if config.control_agent != "off":
        raise HaConfigError(
            "control_plane.agent is auto, and this control plane runs in HA "
            "mode (PostgreSQL and a cluster key): every replica would start a "
            "loopback agent and fight over the one control node row. Set "
            "control_plane.agent to off (SPARK_PULSE_CONTROL_AGENT=off, or "
            "`spark-pulse start --control-only`) on every replica."
        )
    try:
        # After a rotation or a restore, name any sealed row this key cannot
        # open now rather than at its first use (#442).
        from spark_pulse import key_rotation

        unreadable = key_rotation.sweep(cluster.cluster_key())
        if unreadable:
            logging.getLogger(__name__).error(
                "these sealed rows do not open with the cluster key in use: %s",
                "; ".join(unreadable[:10]),
            )
    except Exception as exc:  # noqa: BLE001 - a report, never a reason not to start
        logging.getLogger(__name__).warning("could not check the sealed rows: %s", exc)
    import time

    if not hasattr(time, "CLOCK_BOOTTIME"):
        raise HaConfigError(
            "HA mode self-fences on CLOCK_BOOTTIME, which counts suspend and "
            "VM freezes; this platform has none, so a replica cannot run here."
        )
    url = config.advertise_url
    if not url:
        raise HaConfigError(
            "control_plane.advertise_url is empty: in HA mode every replica "
            "must say the https:// address the others and the agents reach it "
            "at (SPARK_PULSE_ADVERTISE_URL), because it is what the lease "
            "carries and what a standby proxies to."
        )
    if not url.lower().startswith("https://"):
        raise HaConfigError(
            f"control_plane.advertise_url is {url!r}: in HA mode it must be "
            "https://, because standbys and agents reach the leader through "
            "it and the operator terminates TLS in front of every replica."
        )


def assert_safe_startup(host: str | None = None) -> None:
    """Run the startup guards. Auth config first, so its message wins."""
    assert_auth_config_complete()
    assert_bind_is_safe(host)
    config.control_agent  # noqa: B018 — raises ControlAgentError on a typo
    assert_ha_config()
