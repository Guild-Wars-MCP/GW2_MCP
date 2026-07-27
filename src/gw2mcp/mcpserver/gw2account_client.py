"""Authenticated GW2 API client (per-user API keys).

Private account data is cached HERE, in process memory, and never in the
Postgres cache — bank/inventory/unlock/progress contents must not persist in
the database, its backups, or operator view (spec: caching and retention).
"""

from __future__ import annotations

import time
from typing import Any, Callable


class MemoryTtlCache:
    """Process-local TTL cache keyed by tuples whose first element is the
    person_id (enables per-person invalidation on key change)."""

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._store: dict[tuple, tuple[Any, float]] = {}

    def get(self, key: tuple) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, expires = entry
        if expires <= self._now():
            del self._store[key]
            return None
        return value

    def set(self, key: tuple, value: Any, ttl_s: float) -> None:
        self._store[key] = (value, self._now() + ttl_s)

    def delete(self, key: tuple) -> None:
        self._store.pop(key, None)

    def invalidate_person(self, person_id: str) -> None:
        for key in [k for k in self._store if k[0] == person_id]:
            del self._store[key]
