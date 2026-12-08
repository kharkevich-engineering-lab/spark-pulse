"""A small per-key sliding-window limiter, for the endpoints that make rows.

In memory and per process, which is right for what it guards: login and
authorisation requests are proxied to the leader, so one process sees them
all, and a restart forgetting the window costs nothing. The database cap
(``oauth_store.MAX_PENDING``) is what holds when this one is out of reach.
"""

from __future__ import annotations

import collections
import threading
import time


class SlidingWindow:
    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, collections.deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: float | None = None) -> int | None:
        """Count one request. None if allowed, else the seconds to wait."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if len(self._hits) > 10_000:
                for stale in [
                    k
                    for k, q in self._hits.items()
                    if not q or q[-1] <= now - self.window
                ]:
                    del self._hits[stale]
            hits = self._hits.setdefault(key, collections.deque())
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(1, int(hits[0] + self.window - now) + 1)
            hits.append(now)
            return None

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()
