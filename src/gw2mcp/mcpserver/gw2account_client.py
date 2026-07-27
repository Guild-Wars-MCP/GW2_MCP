"""Authenticated GW2 API client (per-user API keys).

Private account data is cached HERE, in process memory, and never in the
Postgres cache — bank/inventory/unlock/progress contents must not persist in
the database, its backups, or operator view (spec: caching and retention).
"""

from __future__ import annotations

import time
from typing import Any, Callable

import httpx

from gw2mcp.common.settings import Settings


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


class Gw2AccountError(Exception):
    """Honest, model-readable authenticated GW2 API failure."""


class Gw2AccountAuthError(Gw2AccountError):
    """401: the stored key was rejected (revoked/invalid)."""


class Gw2AccountNotFound(Gw2AccountError):
    """404: e.g. a character name that doesn't exist."""


class Gw2AccountPermissionError(Gw2AccountError):
    """403: key lacks a permission. .text carries the upstream hint."""

    def __init__(self, text: str) -> None:
        super().__init__(text or "key lacks a required permission")
        self.text = text


class Gw2AccountRateLimited(Gw2AccountError):
    def __init__(self, retry_after_s: float) -> None:
        super().__init__(f"rate limited, retry after {retry_after_s}s")
        self.retry_after_s = retry_after_s


class Gw2AccountClient:
    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self._http = http
        self._settings = settings
        self._cache = MemoryTtlCache()

    async def get(
        self,
        person_id: str,
        key: str,
        path: str,
        *,
        ttl_s: float | None = None,
        **params: Any,
    ) -> Any:
        cache_key = (person_id, path, tuple(sorted(params.items())))
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            resp = await self._http.get(
                f"{self._settings.gw2_api_url}{path}",
                params=params,
                headers={"Authorization": f"Bearer {key}"},
            )
        except httpx.HTTPError as exc:
            raise Gw2AccountError(f"GW2 API unreachable: {exc}") from exc
        if resp.status_code == 401:
            raise Gw2AccountAuthError("GW2 API rejected the stored key")
        if resp.status_code == 403:
            try:
                text = resp.json().get("text", "")
            except (ValueError, AttributeError):
                text = ""
            raise Gw2AccountPermissionError(text)
        if resp.status_code == 404:
            raise Gw2AccountNotFound(f"GW2 API: not found: {path}")
        if resp.status_code == 429:
            raise Gw2AccountRateLimited(float(resp.headers.get("Retry-After", "60")))
        if resp.status_code != 200:
            raise Gw2AccountError(f"GW2 API error {resp.status_code} on {path}")
        value = resp.json()
        self._cache.set(
            cache_key, value, ttl_s if ttl_s is not None else self._settings.gw2_account_ttl_s
        )
        return value

    async def tokeninfo(self, person_id: str, key: str) -> dict:
        return await self.get(
            person_id, key, "/tokeninfo", ttl_s=self._settings.gw2_tokeninfo_ttl_s
        )

    def invalidate_person(self, person_id: str) -> None:
        self._cache.invalidate_person(person_id)

    def invalidate_tokeninfo(self, person_id: str) -> None:
        self._cache.delete((person_id, "/tokeninfo", ()))
