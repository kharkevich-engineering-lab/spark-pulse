"""Where settings and secrets live: files by default, the database in HA mode (#292).

Two stores behind one interface, chosen per call by ``cluster.ha_mode()``:

* :class:`FileConfigStore` -- ``settings.json`` and ``secrets.json`` exactly as
  before (same paths, same 0600, same atomic write). It creates no rows.
* :class:`DbConfigStore` -- one versioned JSON row for settings and one sealed
  row for secrets. The secrets are AES-GCM sealed under the cluster key's
  ``config-secrets`` subkey, so a database dump without the key recovers
  nothing; a wrong key refuses rather than reading as empty.

``oidc_client_secret`` may sit in ``settings.json`` (``config`` reads it from
there first). In the database it is stored with the secrets, never in the clear
settings row.

**The first HA start** imports both files once (:meth:`DbConfigStore.import_files`),
recorded in ``meta`` like the other JSON imports, in one transaction with the
rows, and never run again. The files are left where they are.

**Versions.** Every write bumps the row's version in the same statement that
checks it, so two replicas writing at once cannot lose an update (the loser
re-reads and re-applies its change). A replica sees a change on its next read of
:meth:`version`, which ``config`` polls at most once a second.

Environment overrides are process configuration, not shared state: they keep
their precedence on every replica and are applied above whatever this store
returns.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Callable, Protocol

from sqlalchemy import Float, Integer, String, Text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse import cluster, db

logger = logging.getLogger(__name__)

__all__ = [
    "ConfigStore",
    "FileConfigStore",
    "DbConfigStore",
    "SECRET_SETTING_KEYS",
    "IMPORTED_KEY",
    "FILES",
    "store",
]

#: ``meta`` key set by the one-time import of the two files.
IMPORTED_KEY = "cluster.config_imported"
_PURPOSE = "config-secrets"
_SETTINGS_ROW = "settings"
_SECRETS_ROW = "secrets"
_MAX_RETRIES = 8

#: Settings keys that are secrets: kept in the sealed row in the database.
SECRET_SETTING_KEYS = ("oidc_client_secret",)


class ConfigRow(db.Base):
    """The shared settings: one JSON document and a version."""

    __tablename__ = "cluster_settings"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    body: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


class SecretRow(db.Base):
    """The shared secrets: one sealed document and a version."""

    __tablename__ = "cluster_secrets"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    sealed: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


class ConfigStore(Protocol):
    def load_settings(self) -> dict: ...

    def modify_settings(self, change: Callable[[dict], None]) -> None: ...

    def load_secrets(self) -> dict: ...

    def modify_secrets(self, change: Callable[[dict], None]) -> None: ...

    def version(self) -> object:
        """A token that differs whenever settings changed since it was read."""
        ...


class FileConfigStore:
    """Today's behaviour: the two JSON files, read and written by ``config``."""

    def load_settings(self) -> dict:
        from spark_pulse import config as cfg

        return cfg._load_user_settings()

    def modify_settings(self, change: Callable[[dict], None]) -> None:
        from spark_pulse import config as cfg

        data = cfg._load_user_settings()
        change(data)
        cfg._save_user_settings(data)

    def load_secrets(self) -> dict:
        from spark_pulse import config as cfg

        return cfg._load_secrets()

    def modify_secrets(self, change: Callable[[dict], None]) -> None:
        from spark_pulse import config as cfg

        data = cfg._load_secrets()
        change(data)
        cfg._save_secrets(data)

    def version(self) -> object:
        return None


class DbConfigStore:
    """Settings and secrets as rows, secrets sealed under the cluster key."""

    def __init__(self, *, key: bytes | None = None):
        self._key = key

    @property
    def key(self) -> bytes:
        return self._key if self._key is not None else cluster.cluster_key()

    # -- the one-time import ------------------------------------------------

    def _ensure(self) -> None:
        if not db.is_done(IMPORTED_KEY):
            self.import_files()

    def import_files(self) -> bool:
        """Take ``settings.json`` and ``secrets.json`` into the rows, once.

        True when it imported. Settings keys in :data:`SECRET_SETTING_KEYS` move
        to the sealed row. The marker and the rows land in one transaction, so a
        crash cannot leave "imported" over nothing; a racing replica's whole
        transaction rolls back and the winner's import stands.
        """
        from spark_pulse import config as cfg

        settings = cfg._load_user_settings()
        secrets = cfg._load_secrets()
        for name in SECRET_SETTING_KEYS:
            if name in settings:
                value = settings.pop(name)
                if value and not secrets.get(name):
                    secrets[name] = value
        now = time.time()
        try:
            with db.session_scope() as session:
                if not db.mark_done_within(session, IMPORTED_KEY, str(int(now))):
                    return False
                if session.get(ConfigRow, _SETTINGS_ROW) is None:
                    session.add(
                        ConfigRow(
                            name=_SETTINGS_ROW,
                            version=1,
                            body=json.dumps(settings),
                            updated_at=now,
                        )
                    )
                if session.get(SecretRow, _SECRETS_ROW) is None:
                    session.add(
                        SecretRow(
                            name=_SECRETS_ROW,
                            version=1,
                            sealed=self._seal(secrets),
                            updated_at=now,
                        )
                    )
        except IntegrityError:
            return False  # another replica imported at the same moment
        logger.info("imported settings.json and secrets.json into the database")
        return True

    # -- sealing --------------------------------------------------------------

    def _seal(self, secrets: dict) -> str:
        return cluster.seal(
            _PURPOSE, json.dumps(secrets).encode(), _SECRETS_ROW.encode(), key=self.key
        )

    def _open(self, sealed: str) -> dict:
        if not sealed:
            return {}
        raw = cluster.unseal(_PURPOSE, sealed, _SECRETS_ROW.encode(), key=self.key)
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    # -- settings -------------------------------------------------------------

    def load_settings(self) -> dict:
        self._ensure()
        with db.session_scope() as session:
            row = session.get(ConfigRow, _SETTINGS_ROW)
            body = row.body if row is not None else "{}"
        data = json.loads(body or "{}")
        return data if isinstance(data, dict) else {}

    def modify_settings(self, change: Callable[[dict], None]) -> None:
        self._ensure()
        for _ in range(_MAX_RETRIES):
            with db.session_scope() as session:
                row = session.get(ConfigRow, _SETTINGS_ROW)
                if row is None:
                    session.add(
                        ConfigRow(
                            name=_SETTINGS_ROW, version=1, body="{}", updated_at=0.0
                        )
                    )
                    continue
                data = json.loads(row.body or "{}")
                seen = row.version
                change(data)
                moved = session.execute(
                    update(ConfigRow)
                    .where(ConfigRow.name == _SETTINGS_ROW, ConfigRow.version == seen)
                    .values(
                        version=seen + 1,
                        body=json.dumps(data),
                        updated_at=time.time(),
                    )
                )
                if moved.rowcount:
                    return
        raise RuntimeError("could not write the settings: lost the race repeatedly")

    # -- secrets --------------------------------------------------------------

    def load_secrets(self) -> dict:
        self._ensure()
        with db.session_scope() as session:
            row = session.get(SecretRow, _SECRETS_ROW)
            sealed = row.sealed if row is not None else ""
        return self._open(sealed)

    def modify_secrets(self, change: Callable[[dict], None]) -> None:
        self._ensure()
        for _ in range(_MAX_RETRIES):
            with db.session_scope() as session:
                row = session.get(SecretRow, _SECRETS_ROW)
                if row is None:
                    session.add(
                        SecretRow(
                            name=_SECRETS_ROW,
                            version=1,
                            sealed=self._seal({}),
                            updated_at=0.0,
                        )
                    )
                    continue
                data = self._open(row.sealed)
                seen = row.version
                change(data)
                moved = session.execute(
                    update(SecretRow)
                    .where(SecretRow.name == _SECRETS_ROW, SecretRow.version == seen)
                    .values(
                        version=seen + 1,
                        sealed=self._seal(data),
                        updated_at=time.time(),
                    )
                )
                if moved.rowcount:
                    return
        raise RuntimeError("could not write the secrets: lost the race repeatedly")

    def version(self) -> object:
        self._ensure()
        with db.session_scope() as session:
            row = session.get(ConfigRow, _SETTINGS_ROW)
            return (row.version, row.updated_at) if row is not None else None


FILES = FileConfigStore()


def store() -> ConfigStore:
    """The store for this process: the database in HA mode, the files otherwise."""
    return DbConfigStore() if cluster.ha_mode() else FILES
