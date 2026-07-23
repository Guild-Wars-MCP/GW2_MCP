from __future__ import annotations

import time

import httpx
import pytest

from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.deps import ServerDeps
from gw2mcp.mcpserver.gw2api_client import Gw2ApiClient
from gw2mcp.mcpserver.ratelimit import AsyncRateLimiter
from gw2mcp.mcpserver.wiki_client import WikiClient


class InMemoryCacheRepo:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], tuple[object, float]] = {}

    async def get(self, namespace: str, key: str):
        entry = self.store.get((namespace, key))
        if entry is None:
            return None
        value, expires = entry
        return value if expires > time.monotonic() else None

    async def set(self, namespace: str, key: str, value, ttl_s: int) -> None:
        self.store[(namespace, key)] = (value, time.monotonic() + ttl_s)


class FakeNameIndex:
    def __init__(self, entries: dict[str, list[dict]] | None = None, populated: bool = True):
        self.entries = entries or {}
        self.populated = populated
        self.warm_requested: list[str] = []

    async def status(self, kind: str) -> dict:
        return {
            "populated": self.populated,
            "indexed_count": len(self.entries.get(kind, [])),
            "total_count": len(self.entries.get(kind, [])) or None,
        }

    async def lookup(self, kind: str, name: str, limit: int = 10) -> list[dict]:
        needle = name.strip().lower()
        return [e for e in self.entries.get(kind, []) if needle in e["name"].lower()][:limit]

    def ensure_warm(self, kind: str) -> None:
        self.warm_requested.append(kind)


class FakePoiIndex:
    def __init__(
        self,
        matches: list[dict] | None = None,
        populated: bool = True,
        build_id: int = 155000,
    ):
        self.matches = matches or []
        self.populated = populated
        self.build_id = build_id
        self.warm_requested: list[int | None] = []

    async def status(self, current_build: int | None) -> dict:
        populated = self.populated and (
            current_build is None or current_build == self.build_id
        )
        return {
            "populated": populated,
            "indexed_count": len(self.matches),
            "total_count": len(self.matches) or None,
        }

    async def lookup(self, name: str, limit: int = 10) -> list[dict]:
        needle = name.strip().lower()
        return [m for m in self.matches if needle in m["name"].lower()][:limit]

    def ensure_warm(self, target_build: int | None) -> None:
        self.warm_requested.append(target_build)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        # port 1 -> connection refused fast; unit tests never touch Postgres
        database_url="postgresql://postgres:postgres@127.0.0.1:1/postgres",
        run_log_path=str(tmp_path / "runs.jsonl"),
        wiki_rate_per_sec=10_000.0,
    )


@pytest.fixture
def cache() -> InMemoryCacheRepo:
    return InMemoryCacheRepo()


@pytest.fixture
def name_index() -> FakeNameIndex:
    return FakeNameIndex(
        entries={
            "item": [{"id": 19721, "name": "Glob of Ectoplasm"}],
            "skill": [{"id": 5501, "name": "Meteor Shower"}],
        }
    )


@pytest.fixture
def poi_index() -> FakePoiIndex:
    return FakePoiIndex(
        matches=[
            {
                "name": "Mabon Waypoint",
                "type": "waypoint",
                "chat_link": "[&BDoBAAA=]",
                "map": "Caledon Forest",
                "continent": "Tyria",
            }
        ]
    )


@pytest.fixture
async def http_client():
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def wiki_client(http_client, cache, settings) -> WikiClient:
    return WikiClient(http_client, cache, AsyncRateLimiter(settings.wiki_rate_per_sec), settings)


@pytest.fixture
def gw2_client(http_client, cache, name_index, poi_index, settings) -> Gw2ApiClient:
    return Gw2ApiClient(http_client, cache, name_index, poi_index, settings)


@pytest.fixture
def server_deps(settings, cache, http_client, wiki_client, gw2_client) -> ServerDeps:
    return ServerDeps(
        settings=settings,
        pool=None,
        http=http_client,
        cache=cache,
        wiki=wiki_client,
        gw2=gw2_client,
    )
