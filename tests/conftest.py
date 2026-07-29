from __future__ import annotations

import time

import httpx
import pytest

from gw2mcp.agent.types import LLMResponse, ToolCall, ToolResult, Usage
from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.deps import ServerDeps
from gw2mcp.mcpserver.gw2account_client import Gw2AccountClient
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


class FakeProvider:
    """In-memory LLMProvider: loop-behavior tests script LLMResponse sequences
    against it, decoupled from any provider's wire format (those are covered
    by the per-provider contract tests in tests/test_provider_*.py).

    Responses pop in order; when wrapup_response is set, any
    tool_choice_none=True call (the round-cap wrapup path) returns it instead.
    """

    def __init__(
        self,
        responses: list[LLMResponse],
        wrapup_response: LLMResponse | None = None,
    ) -> None:
        self._responses = list(responses)
        self._wrapup = wrapup_response
        self.sent_histories: list[list] = []

    def user_message(self, text: str):
        return {"role": "user", "content": text}

    def assistant_message(self, text: str):
        return {"role": "assistant", "content": text}

    def tool_result_messages(self, results: list[ToolResult]) -> list:
        return [
            {
                "role": "tool_result",
                "call_id": r.call_id,
                "content": r.content,
                "is_error": r.is_error,
            }
            for r in results
        ]

    async def send(self, history, tools, *, system_prompt, tool_choice_none=False):
        self.sent_histories.append(list(history))
        if tool_choice_none and self._wrapup is not None:
            return self._wrapup
        return self._responses.pop(0)


def llm_text(text: str) -> LLMResponse:
    return LLMResponse(
        stop_reason="end_turn",
        text=text,
        tool_calls=[],
        usage=Usage(1000, 200),
        raw_message={"role": "assistant", "content": text},
    )


def llm_tool_use(name: str = "wiki_get_page", arguments: dict | None = None) -> LLMResponse:
    call = ToolCall(id="tu_1", name=name, arguments=arguments or {"title": "Skyscale"})
    return LLMResponse(
        stop_reason="tool_use",
        text="",
        tool_calls=[call],
        usage=Usage(1000, 200),
        raw_message={"role": "assistant", "content": f"<opaque tool_use {name}>"},
    )


# Shared by the per-provider wire-contract tests (tests/test_provider_*.py).
TOOL_SCHEMAS = [
    {
        "name": "wiki_get_page",
        "description": "Fetch a wiki page",
        "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}},
    }
]


def oai_completion(message: dict, finish_reason: str) -> dict:
    """A minimal OpenAI Chat Completions response body (also OpenRouter's shape)."""
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200},
    }


def llm_refusal() -> LLMResponse:
    return LLMResponse(
        stop_reason="refusal",
        text="",
        tool_calls=[],
        usage=Usage(1000, 200),
        raw_message={"role": "assistant", "content": ""},
    )


class FakeNameIndex:
    def __init__(self, entries: dict[str, list[dict]] | None = None, populated: bool = True):
        self.entries = entries or {}
        self.populated = populated
        self.warm_requested: list[str] = []
        # Call tracking (Task 17): proves a bound-check rejection short-
        # circuits before any "DB" work — the real NameIndexRepo would query
        # Postgres at exactly these call sites.
        self.status_calls: list[str] = []
        self.lookup_calls: list[tuple[str, str]] = []

    async def status(self, kind: str) -> dict:
        self.status_calls.append(kind)
        return {
            "populated": self.populated,
            "indexed_count": len(self.entries.get(kind, [])),
            "total_count": len(self.entries.get(kind, [])) or None,
        }

    async def lookup(self, kind: str, name: str, limit: int = 10) -> list[dict]:
        self.lookup_calls.append((kind, name))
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
        # Call tracking (Task 17): see FakeNameIndex above.
        self.status_calls: list[int | None] = []
        self.lookup_calls: list[str] = []

    async def status(self, current_build: int | None) -> dict:
        self.status_calls.append(current_build)
        populated = self.populated and (
            current_build is None or current_build == self.build_id
        )
        return {
            "populated": populated,
            "indexed_count": len(self.matches),
            "total_count": len(self.matches) or None,
        }

    async def lookup(self, name: str, limit: int = 10) -> list[dict]:
        self.lookup_calls.append(name)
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
def gw2account_client(http_client, settings) -> Gw2AccountClient:
    return Gw2AccountClient(http_client, settings)


@pytest.fixture
def server_deps(
    settings, cache, http_client, wiki_client, gw2_client, gw2account_client
) -> ServerDeps:
    return ServerDeps(
        settings=settings,
        pool=None,
        http=http_client,
        cache=cache,
        wiki=wiki_client,
        gw2=gw2_client,
        gw2account=gw2account_client,
    )
