"""Async rate limiter enforcing the wiki politeness ceiling (spec §6.2, ≤2 req/s).

Slot reservation happens under the lock; sleeping happens outside it, so
concurrent callers queue for evenly spaced slots instead of serializing on
each other's sleeps. Process-local, which is correct while a single server
process fronts the wiki regardless of how many MCP clients attach.
"""

from __future__ import annotations

import asyncio
import time


class AsyncRateLimiter:
    def __init__(self, rate_per_sec: float) -> None:
        self._interval = 1.0 / rate_per_sec
        self._next_slot = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
        wait = slot - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
