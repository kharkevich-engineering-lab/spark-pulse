"""Where settings and secrets live: files by default, the database in HA mode (#292).

Two stores behind one interface, chosen per call by ``cluster.ha_mode()``:

* :class:`FileConfigStore` -- ``settings.json`` and ``secrets.json`` exactly as
  before (same paths, same 0600, same atomic write). It creates no rows.
* :class:`DbConfigStore` -- one versioned settings row and one sealed secrets
  row, always written together in one transaction. The sealed row is AES-GCM
  under the cluster key's ``config-secrets`` subkey, with the row name and its
  version as associated data, so a dump without the key recovers nothing, a
  wrong key refuses rather than reading as empty, and a row copied to another
  version fails.

**One catalogue of secret-bearing settings** (:func:`split_settings`): the
top-level keys in :data:`SECRET_SETTING_KEYS` (``oidc_client_secret``) and the credential fields of each ``model_sources``
entry (:data:`SECRET_SOURCE_FIELDS`) are moved into the sealed row on every
write and merged back on read. The clear settings row never holds one.

**Per replica, not shared** (:data:`LOCAL_KEYS`): ``database_url`` is how a
replica finds the database at all, and may carry a password, so it never enters
either row. It stays in this replica's own 0600 ``settings.json``; ``split``
drops it, ``join`` never restores it, and ``config`` layers the local value
back on top of what the store returns.

**The import** (:meth:`DbConfigStore.import_files`) happens once, on the first
HA start, recorded in ``meta`` in the same transaction as the rows. It reads
the files *strictly*: a file that is unreadable or not a JSON object aborts the
import without the marker and says why (:class:`ConfigImportError`), because an
empty import marked done would discard the settings for good. After a
successful import the secrets are scrubbed from the files (rewritten 0600 with
a note that they live in the cluster store), on the importing replica and on
every other replica the first time it sees the import is done (only values
equal to the sealed ones; a differing local value stays, with a warning);
``database_url`` stays in ``settings.json``. ``spark-pulse cluster
adopt-settings`` imports another replica's files explicitly; with ``--force``
the imported secrets are merged over the sealed ones (an empty or scrubbed file
never replaces them) and both files must be named.

**Reads are cached** per store with the settings version as the invalidation
token. A version check runs at most once a second; from a running event loop it
is handed to a background thread instead, so a request never waits on the
database. A transient database error serves the last good value.

Environment overrides are process configuration, not shared state: they keep
their precedence on every replica and are applied above whatever this returns.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Protocol

from sqlalchemy import Float, Integer, String, Text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse import cluster, db

logger = logging.getLogger(__name__)

__all__ = [
    "ConfigStore",
    "FileConfigStore",
    "DbConfigStore",
    "ConfigImportError",
    "SECRET_SETTING_KEYS",
    "LOCAL_KEYS",
    "SECRET_SOURCE_FIELDS",
    "IMPORTED_KEY",
    "REFRESH_SECONDS",
    "FILES",
    "store",
    "split_settings",
    "join_settings",
    "check_ready",
    "warm",
]

#: ``meta`` key set by the one-time import of the two files.
IMPORTED_KEY = "cluster.config_imported"
_PURPOSE = "config-secrets"
_SETTINGS_ROW = "settings"
_SECRETS_ROW = "secrets"
_MAX_RETRIES = 8

#: How often a replica looks at the shared version.
REFRESH_SECONDS = 1.0

#: Top-level settings keys whose value is sealed, never in the clear row.
SECRET_SETTING_KEYS = ("oidc_client_secret",)
#: Settings that are per replica, not shared state: kept out of the shared row
#: and the join, never sealed into the cluster store. ``database_url`` is how a
#: replica finds the database at all, so it stays in its own 0600 file.
LOCAL_KEYS = ("database_url",)
#: Credential fields of a ``model_sources`` entry.
SECRET_SOURCE_FIELDS = ("token", "api_key", "hf_token", "password", "secret")
#: What the scrub removes from ``settings.json``: ``database_url`` stays, since
#: it can be how the process finds the database to read the rest from.
_SCRUB_SETTING_KEYS = ("oidc_client_secret",)

NOTE_KEY = "_cluster_store_note"
NOTE = (
    "secrets live in the cluster store (the database); this file no longer holds them"
)


class ConfigImportError(RuntimeError):
    """The files cannot be imported: unreadable, or not a JSON object."""


class ConfigRow(db.Base):
    """The shared settings, secrets removed: one JSON document and a version."""

    __tablename__ = "cluster_settings"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    body: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


class SecretRow(db.Base):
    """Everything secret, sealed: ``{"secrets": {...}, "settings": {...}}``."""

    __tablename__ = "cluster_secrets"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    sealed: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


# -- the secret catalogue --------------------------------------------------------


def split_settings(settings: dict) -> tuple[dict, dict]:
    """``(clean, secret_part)``: the settings with every secret moved out."""
    clean = copy.deepcopy(settings)
    for name in LOCAL_KEYS:
        clean.pop(name, None)
    secret: dict[str, Any] = {}
    for name in SECRET_SETTING_KEYS:
        if name in clean:
            secret[name] = clean.pop(name)
    sources = clean.get("model_sources")
    if isinstance(sources, list):
        tokens: dict[str, dict] = {}
        for index, entry in enumerate(sources):
            if not isinstance(entry, dict):
                continue
            found = {f: entry.pop(f) for f in SECRET_SOURCE_FIELDS if f in entry}
            if found:
                tokens[str(index)] = found
        if tokens:
            secret["model_sources"] = tokens
    return clean, secret


def _merge_secret_part(held: dict, new: dict) -> dict:
    """``new`` over ``held``, per ``model_sources`` entry rather than wholesale."""
    merged = copy.deepcopy(held)
    for name, value in new.items():
        if name == "model_sources" and isinstance(value, dict):
            sources = dict(merged.get("model_sources") or {})
            for index, found in value.items():
                sources[index] = {**(sources.get(index) or {}), **found}
            merged["model_sources"] = sources
        else:
            merged[name] = value
    return merged


def join_settings(clean: dict, secret: dict) -> dict:
    """The inverse of :func:`split_settings`."""
    joined = copy.deepcopy(clean)
    for name in SECRET_SETTING_KEYS:
        if name in secret:
            joined[name] = secret[name]
    sources = joined.get("model_sources")
    for index, found in (secret.get("model_sources") or {}).items():
        if isinstance(sources, list) and int(index) < len(sources):
            if isinstance(sources[int(index)], dict):
                sources[int(index)].update(found)
    return joined


class ConfigStore(Protocol):
    def load_settings(self) -> dict: ...

    def modify_settings(self, change: Callable[[dict], None]) -> None: ...

    def load_secrets(self) -> dict: ...

    def modify_secrets(self, change: Callable[[dict], None]) -> None: ...

    def version(self) -> object:
        """A token that differs whenever the shared state changed."""
        ...

    def load_versioned(self) -> tuple[object, dict]:
        """``(version, settings)`` from one read, never two."""
        ...


class FileConfigStore:
    """Today's behaviour: the two JSON files, read and written by ``config``."""

    def load_settings(self) -> dict:
        from spark_pulse import config as cfg

        return cfg._load_user_settings()

    def modify_settings(self, change: Callable[[dict], None]) -> None:
        from spark_pulse import config as cfg

        from spark_pulse.tools.atomic_json import file_lock

        # Load, change and save under one lock: two writers (threads of this
        # process, or the CLI beside it) otherwise each save their own copy and
        # lose the other's keys.
        with file_lock(cfg._SETTINGS_PATH):
            data = cfg._load_user_settings()
            change(data)
            cfg._save_user_settings(data)

    def load_secrets(self) -> dict:
        from spark_pulse import config as cfg

        return cfg._load_secrets()

    def modify_secrets(self, change: Callable[[dict], None]) -> None:
        from spark_pulse import config as cfg

        from spark_pulse.tools.atomic_json import file_lock

        with file_lock(cfg._SECRETS_PATH):
            data = cfg._load_secrets()
            change(data)
            cfg._save_secrets(data)

    def version(self) -> object:
        return None

    def load_versioned(self) -> tuple[object, dict]:
        return None, self.load_settings()


FILES = FileConfigStore()


# -- strict file reads -----------------------------------------------------------


def _read_strict(path: Path) -> dict:
    """A JSON object from ``path``; ``{}`` only when the file is absent."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigImportError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise ConfigImportError(f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ConfigImportError(f"{path} is not a JSON object")
    return data


class DbConfigStore:
    """Settings and secrets as rows, secrets sealed under the cluster key."""

    def __init__(self, *, key: bytes | None = None):
        self._key = key
        self._lock = threading.RLock()
        self._snap: tuple[int, dict, dict] | None = None  # version, settings, secrets
        self._checked = 0.0
        self._refreshing = False
        self._imported = False
        #: A fatal error the background refresh met, raised on the next read.
        self._error: BaseException | None = None

    @property
    def key(self) -> bytes:
        return self._key if self._key is not None else cluster.cluster_key()

    # -- the one-time import ------------------------------------------------

    def _ensure(self) -> None:
        if self._imported:
            return
        if not db.is_done(IMPORTED_KEY):
            self.import_files()
        self._imported = True  # a marker is never removed, so it stays true
        # The import is done, by us or by another replica: this machine's own
        # files must not keep a second copy of what is sealed in the database.
        from spark_pulse import config as cfg

        sealed = self._sealed_parts()
        if sealed is not None:
            scrub_files(cfg._SETTINGS_PATH, cfg._SECRETS_PATH, *sealed)

    def _sealed_parts(self) -> tuple[dict, dict] | None:
        """``(secrets, secret settings)`` as sealed now, or None when unreadable."""
        try:
            with db.session_scope() as session:
                srow = session.get(SecretRow, _SECRETS_ROW)
                if srow is None:
                    return None
                opened = self._open(srow.sealed, srow.version)
            return opened["secrets"], opened["settings"]
        except cluster.ClusterKeyError:
            raise
        except Exception:
            logger.warning("could not read the sealed secrets to scrub against")
            return None

    def import_files(
        self,
        settings_path: Path | None = None,
        secrets_path: Path | None = None,
        *,
        force: bool = False,
    ) -> bool:
        """Take ``settings.json`` and ``secrets.json`` into the rows, once.

        True when it imported. The files are read strictly: any problem raises
        :class:`ConfigImportError` and nothing is written, marker included. With
        explicit paths (``adopt-settings``) the files are another replica's and
        are left alone; with the defaults the secrets are scrubbed from them
        afterwards. ``force`` replaces rows an earlier import wrote.
        """
        from spark_pulse import config as cfg

        if not force and db.is_done(IMPORTED_KEY):
            return False  # done already: do not even read the files
        explicit = settings_path is not None or secrets_path is not None
        settings_path = settings_path or cfg._SETTINGS_PATH
        secrets_path = secrets_path or cfg._SECRETS_PATH
        try:
            settings = _read_strict(settings_path)
            secrets = _read_strict(secrets_path)
        except ConfigImportError as exc:
            logger.error("settings were NOT imported into the database: %s", exc)
            raise
        if force and secrets and set(secrets) <= {"_note"}:
            raise ConfigImportError(
                f"{secrets_path} holds only its scrub note: it was already "
                "imported, and forcing it would replace the sealed secrets with "
                "nothing"
            )
        secrets.pop("_note", None)
        settings.pop(NOTE_KEY, None)
        clean, secret_part = split_settings(settings)
        now = time.time()
        try:
            with db.session_scope() as session:
                fresh = db.mark_done_within(session, IMPORTED_KEY, str(int(now)))
                if not fresh and not force:
                    return False
                crow = session.get(ConfigRow, _SETTINGS_ROW)
                srow = session.get(SecretRow, _SECRETS_ROW)
                version = (crow.version + 1) if crow is not None else 1
                body = json.dumps(clean)
                if srow is not None and srow.sealed:
                    # Merge over what is sealed: a forced import adds and
                    # updates, it never empties.
                    held = self._open(srow.sealed, srow.version)
                    secrets = {**held["secrets"], **secrets}
                    secret_part = _merge_secret_part(held["settings"], secret_part)
                sealed = self._seal(
                    {"secrets": secrets, "settings": secret_part}, version
                )
                if crow is None:
                    session.add(
                        ConfigRow(
                            name=_SETTINGS_ROW,
                            version=version,
                            body=body,
                            updated_at=now,
                        )
                    )
                else:
                    crow.version, crow.body, crow.updated_at = version, body, now
                if srow is None:
                    session.add(
                        SecretRow(
                            name=_SECRETS_ROW,
                            version=version,
                            sealed=sealed,
                            updated_at=now,
                        )
                    )
                else:
                    srow.version, srow.sealed, srow.updated_at = version, sealed, now
        except IntegrityError:
            return False  # another replica imported at the same moment
        with self._lock:
            self._snap = (version, join_settings(clean, secret_part), dict(secrets))
            self._checked = time.monotonic()
            self._error = None
        logger.info("imported the settings and secrets files into the database")
        if not explicit:
            scrub_files(settings_path, secrets_path, secrets, secret_part)
        return True

    # -- sealing --------------------------------------------------------------

    @staticmethod
    def _aad(version: int) -> bytes:
        return f"{_SECRETS_ROW}:{version}".encode()

    def _seal(self, payload: dict, version: int) -> str:
        return cluster.seal(
            _PURPOSE, json.dumps(payload).encode(), self._aad(version), key=self.key
        )

    def _open(self, sealed: str, version: int) -> dict:
        if not sealed:
            return {"secrets": {}, "settings": {}}
        raw = cluster.unseal(_PURPOSE, sealed, self._aad(version), key=self.key)
        data = json.loads(raw)
        return {
            "secrets": dict((data or {}).get("secrets") or {}),
            "settings": dict((data or {}).get("settings") or {}),
        }

    # -- reads, cached ----------------------------------------------------------

    def _read(self) -> tuple[int, dict, dict]:
        self._ensure()
        for _ in range(3):
            with db.session_scope() as session:
                crow = session.get(ConfigRow, _SETTINGS_ROW)
                srow = session.get(SecretRow, _SECRETS_ROW)
                if crow is None or srow is None:
                    return (0, {}, {})
                consistent = crow.version == srow.version
                clean = json.loads(crow.body or "{}")
                opened = self._open(srow.sealed, srow.version)
                version = crow.version
            if consistent:
                break
        return (
            version,
            join_settings(clean, opened["settings"]),
            opened["secrets"],
        )

    def _refresh(self) -> tuple[int, dict, dict] | None:
        try:
            self._ensure()
            with db.session_scope() as session:
                crow = session.get(ConfigRow, _SETTINGS_ROW)
                current = crow.version if crow is not None else 0
            with self._lock:
                snap = self._snap
            if snap is None or snap[0] != current:
                snap = self._read()
            with self._lock:
                self._snap = snap
                self._checked = time.monotonic()
                self._error = None
            return snap
        except (cluster.ClusterKeyError, ConfigImportError):
            # A wrong key must refuse, never serve a stale value; and the
            # next refresh waits its turn rather than hammering the database.
            with self._lock:
                self._checked = time.monotonic()
            raise
        except Exception:
            with self._lock:
                snap = self._snap
                self._checked = time.monotonic()
            if snap is None:
                raise
            logger.warning("shared settings unreachable; using the last good value")
            return snap

    def _snapshot(self) -> tuple[int, dict, dict]:
        with self._lock:
            snap = self._snap
            recent = time.monotonic() - self._checked < REFRESH_SECONDS
            error = self._error  # the background refresh met a fatal one
            if error is not None and recent:
                raise error
            fresh = snap is not None and recent
            if fresh:
                return snap  # type: ignore[return-value]
            if snap is not None and _on_event_loop():
                if not self._refreshing:
                    self._refreshing = True
                    threading.Thread(target=self._refresh_quietly, daemon=True).start()
                if error is not None:
                    raise error  # never the stale value, until a refresh clears it
                return snap
        result = self._refresh()
        assert result is not None
        return result

    def _refresh_quietly(self) -> None:
        """The background refresh. It alone owns ``_refreshing``."""
        try:
            self._refresh()
        except (cluster.ClusterKeyError, ConfigImportError) as exc:
            logger.error("the shared settings cannot be read: %s", exc)
            with self._lock:
                self._error = exc
        except Exception:
            logger.warning("could not refresh the shared settings", exc_info=True)
        finally:
            self._refreshing = False

    def load_settings(self) -> dict:
        return copy.deepcopy(self._snapshot()[1])

    def load_secrets(self) -> dict:
        return copy.deepcopy(self._snapshot()[2])

    def version(self) -> object:
        return self._snapshot()[0]

    def load_versioned(self) -> tuple[object, dict]:
        snap = self._snapshot()
        return snap[0], copy.deepcopy(snap[1])

    # -- writes: both rows, one transaction -----------------------------------

    def _modify(
        self,
        settings_change: Callable[[dict], None] | None,
        secrets_change: Callable[[dict], None] | None,
    ) -> None:
        self._ensure()
        for _ in range(_MAX_RETRIES):
            with db.session_scope() as session:
                crow = session.get(ConfigRow, _SETTINGS_ROW)
                srow = session.get(SecretRow, _SECRETS_ROW)
                if crow is None or srow is None:
                    if crow is None:
                        session.add(
                            ConfigRow(
                                name=_SETTINGS_ROW, version=1, body="{}", updated_at=0.0
                            )
                        )
                    if srow is None:
                        session.add(
                            SecretRow(
                                name=_SECRETS_ROW,
                                version=1,
                                sealed=self._seal({"secrets": {}, "settings": {}}, 1),
                                updated_at=0.0,
                            )
                        )
                    continue
                seen = crow.version
                opened = self._open(srow.sealed, srow.version)
                settings = join_settings(
                    json.loads(crow.body or "{}"), opened["settings"]
                )
                secrets = opened["secrets"]
                before = (copy.deepcopy(settings), copy.deepcopy(secrets))
                if settings_change is not None:
                    settings_change(settings)
                if secrets_change is not None:
                    secrets_change(secrets)
                if (settings, secrets) == before:
                    return  # nothing changed (deleting an absent key): no new version
                clean, secret_part = split_settings(settings)
                installed = (
                    seen + 1,
                    join_settings(clean, secret_part),
                    copy.deepcopy(secrets),
                )
                now = time.time()
                moved = session.execute(
                    update(ConfigRow)
                    .where(ConfigRow.name == _SETTINGS_ROW, ConfigRow.version == seen)
                    .values(version=seen + 1, body=json.dumps(clean), updated_at=now)
                )
                if not moved.rowcount:
                    continue
                session.execute(
                    update(SecretRow)
                    .where(SecretRow.name == _SECRETS_ROW)
                    .values(
                        version=seen + 1,
                        sealed=self._seal(
                            {"secrets": secrets, "settings": secret_part}, seen + 1
                        ),
                        updated_at=now,
                    )
                )
            with self._lock:
                self._snap = installed
                self._checked = time.monotonic()
                self._error = None
            return
        raise RuntimeError("could not write the shared settings: lost the race")

    def modify_settings(self, change: Callable[[dict], None]) -> None:
        self._modify(change, None)

    def modify_secrets(self, change: Callable[[dict], None]) -> None:
        self._modify(None, change)


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


# -- scrubbing the files after an import -------------------------------------------


def scrub_files(
    settings_path: Path,
    secrets_path: Path,
    sealed_secrets: dict,
    sealed_settings: dict,
) -> None:
    """Remove from the files exactly the secrets the database holds unchanged.

    ``sealed_secrets`` and ``sealed_settings`` are what the sealed row holds
    (``secrets`` and the secret part of the settings). A local value is removed
    only when it equals the sealed one; a value that differs, or that the
    database lacks, was never imported (this replica's own token, say) and
    stays in the file, with a warning naming the keys.
    """
    from spark_pulse.tools.atomic_json import file_lock

    kept: list[str] = []
    try:
        with file_lock(settings_path), file_lock(secrets_path):
            _scrub_locked(
                settings_path, secrets_path, sealed_secrets, sealed_settings, kept
            )
    except (ConfigImportError, OSError):
        logger.warning(
            "could not scrub the secrets from the local files", exc_info=True
        )
    if kept:
        logger.warning(
            "left %s in this replica's local files: they differ from what the "
            "cluster store holds, so they were not imported; run `spark-pulse "
            "cluster adopt-settings --force --settings F --secrets F` to take "
            "them, or remove them by hand",
            ", ".join(kept),
        )


def _scrub_locked(
    settings_path: Path,
    secrets_path: Path,
    sealed_secrets: dict,
    sealed_settings: dict,
    kept: list[str],
) -> None:
    from spark_pulse.tools.atomic_json import write_json_atomic

    if settings_path.exists():
        settings = _read_strict(settings_path)
        clean = copy.deepcopy(settings)
        for name in _SCRUB_SETTING_KEYS:
            if name in clean:
                if sealed_settings.get(name) == clean[name]:
                    clean.pop(name)
                else:
                    kept.append(name)
        sealed_sources = sealed_settings.get("model_sources") or {}
        for index, entry in enumerate(clean.get("model_sources") or []):
            if not isinstance(entry, dict):
                continue
            held = sealed_sources.get(str(index)) or {}
            for field in SECRET_SOURCE_FIELDS:
                if field in entry:
                    if held.get(field) == entry[field]:
                        entry.pop(field)
                    else:
                        kept.append(f"model_sources[{index}].{field}")
        if clean != settings:
            clean[NOTE_KEY] = NOTE
            write_json_atomic(
                settings_path, clean, mode=0o600, indent=2, private_dir=True
            )
    if secrets_path.exists():
        local = _read_strict(secrets_path)
        remaining = {
            k: v
            for k, v in local.items()
            if k != "_note" and sealed_secrets.get(k) != v
        }
        kept.extend(k for k in remaining)
        wanted = {**remaining, "_note": NOTE}
        if local != wanted and not (not remaining and not local):
            write_json_atomic(
                secrets_path, wanted, mode=0o600, indent=None, private_dir=True
            )


def drop_local_secret(key: str) -> None:
    """Remove one secret from this replica's ``secrets.json`` (HA mode)."""
    from spark_pulse import config as cfg

    from spark_pulse.tools.atomic_json import file_lock

    try:
        with file_lock(cfg._SECRETS_PATH):
            if not cfg._SECRETS_PATH.exists():
                return
            data = _read_strict(cfg._SECRETS_PATH)
            if key in data:
                data.pop(key)
                data["_note"] = NOTE
                cfg._save_secrets(data)
    except (ConfigImportError, OSError):
        logger.warning("could not drop %s from the local secrets file", key)


# -- choosing the store -----------------------------------------------------------

_db_store: tuple[Any, bytes, DbConfigStore] | None = None
_orphan_checked = False


def check_not_orphaned() -> None:
    """Refuse a database that holds cluster rows when no cluster key is set.

    Startup only (:func:`check_ready`): never on the config read path, where a
    database error would break every read. An error here is logged and read as
    not orphaned.

    Falling back to the local files would quietly run on different settings, a
    different HF token and a different SSH identity than the other replicas.
    """
    global _orphan_checked
    if _orphan_checked or not cluster.postgres_configured():
        return
    if cluster.key_configured():
        return
    from spark_pulse.agent import ssh_store

    try:
        held = db.is_done(IMPORTED_KEY) or db.is_done(ssh_store.ADOPTED_KEY)
        if not held:
            with db.session_scope() as session:
                held = session.get(SecretRow, _SECRETS_ROW) is not None or (
                    session.get(ssh_store.SshKeyRow, "bootstrap") is not None
                )
    except Exception:
        # An unreachable database is not evidence of an orphan: the startup
        # database check says what is wrong with it.
        logger.error(
            "could not check whether the database is a cluster's", exc_info=True
        )
        return
    if held:
        raise cluster.ClusterKeyMissing(
            "this database holds cluster settings, secrets or an SSH identity "
            f"sealed with the cluster key; set {cluster.CLUSTER_KEY_FILE_ENV} to "
            "the key file every replica shares (running on this machine's files "
            "instead would silently change the configuration)"
        )
    _orphan_checked = True


def store() -> ConfigStore:
    """The store for this process: the database in HA mode, the files otherwise."""
    global _db_store
    key = cluster.ha_key()
    if key is not None:
        engine = db.engine()
        cached = _db_store
        if cached is None or cached[0] is not engine or cached[1] != key:
            cached = (engine, key, DbConfigStore(key=key))
            _db_store = cached
        return cached[2]
    return FILES


def check_ready() -> None:
    """Startup check (HA): the files can be imported, or already were."""
    try:
        ha = cluster.ha_mode()
        if ha:
            warm()
    except cluster.ClusterKeyError as exc:
        # A configured key that is missing, unreadable or malformed is a start
        # refusal with its reason, never a raw traceback.
        # HA only when a key is configured with PostgreSQL: a key error raised
        # elsewhere is not an HA refusal and must not be worded as one.
        where = " in HA mode" if cluster.ha_configured() else ""
        raise ConfigImportError(
            f"cannot start{where}: the cluster key is unusable ({exc})"
        ) from exc
    except ConfigImportError:
        raise
    except Exception as exc:
        from spark_pulse.config import HaConfigError

        if isinstance(exc, HaConfigError):
            raise
        raise ConfigImportError(
            f"cannot start in HA mode: the shared settings could not be read ({exc})"
        ) from exc
    if not ha:
        check_not_orphaned()


def warm() -> None:
    """Fill the HA store's snapshot, blocking: call it off the event loop.

    A read with no snapshot yet refreshes where it stands, and on the loop
    that is a database round trip (the import and scrub on a first start). The
    startup check and ``lifespan`` call this first, in a thread, so a request
    only ever meets a snapshot that exists.
    """
    current = store()
    if isinstance(current, DbConfigStore):
        # ``_refresh`` runs ``_ensure`` itself. It also reads the settings, so a
        # key that cannot open them (or an unreachable database with nothing
        # held yet) refuses at start, where an operator is watching, rather
        # than at the first request.
        current._refresh()
