"""One place that decides what reaches the log.

Nothing configured logging before this, so the root logger sat at WARNING with
no handler: our own INFO lines went nowhere and only uvicorn's, which bring
their own handlers, reached the journal. This module sets it up once at start.

* The level comes from ``SPARK_PULSE_LOG_LEVEL``, else ``log_level`` in the
  settings, default ``info``. An unknown word falls back to ``info``.
* Lines are plain (``LEVEL logger: message``), with no timestamp, because
  systemd and ``docker logs`` stamp them already.
* Every line, a traceback included, passes
  :func:`spark_pulse.tools.redaction.redact_text` on its way out (flag values,
  URL passwords, named credentials, bearer tokens, token shapes, SQL
  parameters).
* uvicorn keeps its own handlers and does not propagate, so its lines are not
  written twice.
* uvicorn's access log drops successful GET, HEAD and OPTIONS; failures and every change are kept.
* Libraries that narrate every request are held at WARNING.

:func:`warn_once` is the other half: a failure that repeats every pass says so
once per cause, and says again only after the cause has gone and come back.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Hashable

__all__ = ["configure_logging", "resolve_level", "warn_once", "resolved"]

LEVEL_ENV = "SPARK_PULSE_LOG_LEVEL"
DEFAULT_LEVEL = "info"

#: Third-party loggers that write a line per request or per frame at INFO.
QUIET_LOGGERS = (
    "urllib3",
    "httpx",
    "httpcore",
    "docker",
    "paramiko",
    "asyncio",
    "grpc",
    "zeroconf",
    "sqlalchemy.engine",
    "multipart",
    "watchfiles",
)

_HANDLER_MARK = "_spark_pulse_handler"
_FORMAT = "%(levelname)s %(name)s: %(message)s"


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Imported here: this module is imported by the tools it logs for, and
        # the tools package imports them all.
        from spark_pulse.tools.redaction import redact_text

        return redact_text(super().format(record))


#: Methods that only read. A successful one is noise; a successful change is
#: the only trace of who stopped or deleted something, so it is kept.
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _AccessFilter(logging.Filter):
    """uvicorn's access log drops the reads that worked.

    A page open in a browser asks the API every few seconds, and a line for
    each of them is hours of journal for no news. Everything that failed
    (400 and above) is kept, every POST, PUT, PATCH and DELETE is kept, and so
    is everything at ``debug``. No path is left out by name: nothing posts on a
    timer (the page polls with GET, and an agent talks to the control plane
    over its own gRPC listener, not through uvicorn).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if logging.getLogger().level <= logging.DEBUG:
            return True
        args = record.args
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        method, status = str(args[1]).upper(), args[-1]
        if not isinstance(status, int) or status >= 400:
            return True
        return method not in _READ_METHODS


def resolve_level(value: object = None) -> int:
    """The numeric level for a word (``debug`` … ``error``), else INFO."""
    word = str(value or "").strip().upper()
    level = logging.getLevelName(word) if word else None
    if isinstance(level, int):
        return level
    return logging.INFO


def configure_logging(level: object = None) -> int:
    """Set up the root logger once and return its level.

    Safe to call again: the handler is installed once and only the level is
    reapplied. ``level`` overrides the environment and the settings.
    """
    if level is None:
        level = os.environ.get(LEVEL_ENV)
    if level is None:
        from spark_pulse.config import config

        level = config.log_level
    numeric = resolve_level(level)
    root = logging.getLogger()
    if not any(getattr(h, _HANDLER_MARK, False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(_RedactingFormatter(_FORMAT))
        setattr(handler, _HANDLER_MARK, True)
        root.addHandler(handler)
    root.setLevel(numeric)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessFilter) for f in access.filters):
        access.addFilter(_AccessFilter())
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(numeric, logging.WARNING))
    return numeric


# ── Once per cause ───────────────────────────────────────────────────────────

_MAX_KEYS = 512
_seen: dict[Hashable, None] = {}
_seen_lock = threading.Lock()


def warn_once(log: logging.Logger, key: Hashable, message: str, *args: object) -> bool:
    """Warn the first time ``key`` fails, then keep quiet (debug) until
    :func:`resolved` is called for it. Returns whether it warned."""
    with _seen_lock:
        first = key not in _seen
        if first:
            if len(_seen) >= _MAX_KEYS:
                _seen.pop(next(iter(_seen)))
            _seen[key] = None
    if first:
        log.warning(message, *args)
    else:
        log.debug(message, *args)
    return first


def resolved(key: Hashable) -> None:
    """The cause behind ``key`` is gone: the next failure warns again."""
    with _seen_lock:
        _seen.pop(key, None)
