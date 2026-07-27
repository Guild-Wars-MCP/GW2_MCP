# GW2 Authenticated Account API Tools Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add authenticated GW2 API tools (account, storage, characters, unlocks, progress) plus two public recipe tools, so the agent can answer questions with the user's own account context.

**Architecture:** A new `Gw2AccountClient` (authenticated HTTP + process-local in-memory TTL cache, never Postgres) and a `gw2account_tools.py` module with five grouped MCP tools. Identity resolves via OAuth access token (hosted HTTP clients) or an in-process trusted channel set by the agent's tool executor. A required-scope registry drives permission errors from cached `/v2/tokeninfo`.

**Tech Stack:** Python 3.12, FastMCP, httpx, pytest + respx, Fernet (existing `auth/crypto.py`).

**Spec:** `docs/superpowers/specs/2026-07-27-gw2-account-api-design.md` — read it first; it is the authority on behavior.

## Global Constraints

- Account API responses are cached **in process memory only** — never `PostgresCacheRepo`. Bank/inventory/unlock/progress data must never reach the `cache_entries` table.
- Decrypted keys and `person_id` never appear in tool output, tool schemas, or LLM context.
- Limits (exact values): ≤100 entries per response with `truncated: true` when cut; ≤50 ids for `check_ids`/`achievement_ids` (more → structured error, no upstream call); ≤8 upstream HTTP requests per tool invocation (1 account call + ≤7 static-resolution chunks; beyond budget degrade to raw IDs with a note).
- Account cache TTL 60 s (`gw2_account_ttl_s`); tokeninfo TTL 300 s (`gw2_tokeninfo_ttl_s`); static/public data uses the existing build-id-keyed Postgres cache.
- Error contract (spec table): no-identity / no-key / invalid-key / missing-permission are **normal structured dict results** (the agent relays instructions); 429 and 5xx/timeouts raise `ToolError`. Errors are never cached.
- Never ask the user to paste an API key into chat — always point at `<public_base_url>/account` (or Discord `/setkey`).
- All code: `from __future__ import annotations`, match existing module docstring style, run `uv run pytest` from repo root.
- Commit after every task with the exact message given.

---

### Task 1: Settings TTLs + `persons.get_gw2_key`

**Files:**
- Modify: `src/gw2mcp/common/settings.py` (after line 56, `gw2_daily_ttl_s`)
- Modify: `src/gw2mcp/auth/persons.py` (after `set_gw2_key`, ~line 90)
- Test: `tests/test_persons.py`

**Interfaces:**
- Consumes: existing `persons.set_gw2_key`, `FakePool` in `tests/test_persons.py`.
- Produces: `Settings.gw2_account_ttl_s: int = 60`, `Settings.gw2_tokeninfo_ttl_s: int = 300`, `async def get_gw2_key(pool, person_id: str) -> bytes | None`.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_persons.py` (import `get_gw2_key` in the existing import block):

```python
async def test_get_gw2_key_returns_ciphertext():
    pool = FakePool(rows=[{"ciphertext": b"blob"}])
    assert await get_gw2_key(pool, str(PID)) == b"blob"


async def test_get_gw2_key_missing_person_or_key():
    pool = FakePool(rows=[None])
    assert await get_gw2_key(pool, str(PID)) is None
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_persons.py -v` — expect ImportError: `get_gw2_key`.

- [ ] **Step 3: Implement** — in `src/gw2mcp/auth/persons.py` after `set_gw2_key`:

```python
async def get_gw2_key(pool, person_id: str) -> bytes | None:
    row = await pool.fetchrow(
        "select gw2_api_key_ciphertext as ciphertext from persons where person_id = $1",
        person_id,
    )
    return row["ciphertext"] if row else None
```

Note: `FakePool.fetchrow` pops scripted rows, so returning `None` for a missing row already works. In `src/gw2mcp/common/settings.py`, after `gw2_daily_ttl_s: int = 3600` add:

```python
    gw2_account_ttl_s: int = 60  # private account data, in-memory cache only
    gw2_tokeninfo_ttl_s: int = 300
```

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_persons.py -v` — all pass.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/common/settings.py src/gw2mcp/auth/persons.py tests/test_persons.py
git commit -m "feat: persons.get_gw2_key + account/tokeninfo TTL settings"
```

---

### Task 2: Anonymous client — bulk resolution, recipes, catalogs

**Files:**
- Modify: `src/gw2mcp/mcpserver/gw2api_client.py`
- Test: `tests/test_gw2api_client.py`

**Interfaces:**
- Consumes: existing `Gw2ApiClient._get`, `get_build_id`, `cached_call`, `self._cache`, `self._settings.gw2_static_ttl_s`.
- Produces (on `Gw2ApiClient`):
  - `async def get_items_bulk(self, item_ids: list[int], max_requests: int = 7) -> tuple[dict[int, dict], bool]` — (id→item, budget_exhausted)
  - `async def get_achievements_bulk(self, ids: list[int], max_requests: int = 7) -> tuple[dict[int, dict], bool]`
  - `async def find_recipes_for_item(self, item_id: int) -> list[int]`
  - `async def get_recipe(self, recipe_id: int) -> dict`
  - `async def get_catalog(self, kind: str) -> list[dict]` — kinds per `CATALOG_PATHS`
  - `async def get_currencies(self) -> dict[int, dict]`
  - Module constant `CATALOG_PATHS: dict[str, str]`

- [ ] **Step 1: Write the failing tests** — append to `tests/test_gw2api_client.py` (it already has `gw2_client` + respx patterns; `API = "https://api.guildwars2.com/v2"` — reuse or define locally):

```python
API = "https://api.guildwars2.com/v2"


@respx.mock
async def test_get_items_bulk_chunks_and_caches(gw2_client, cache):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/items", params={"ids": "1,2"}).respond(
        json=[{"id": 1, "name": "Iron Ore"}, {"id": 2, "name": "Wood Log"}]
    )
    items, exhausted = await gw2_client.get_items_bulk([1, 2, 1])
    assert items[1]["name"] == "Iron Ore" and items[2]["name"] == "Wood Log"
    assert exhausted is False
    # second call served from cache: no new /items route needed
    items2, _ = await gw2_client.get_items_bulk([1, 2])
    assert items2[1]["name"] == "Iron Ore"


@respx.mock
async def test_get_items_bulk_budget_exhausted(gw2_client):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/items").respond(json=[{"id": 1, "name": "Iron Ore"}])
    items, exhausted = await gw2_client.get_items_bulk(list(range(1, 402)), max_requests=1)
    assert exhausted is True  # 401 distinct ids need 3 chunks, only 1 allowed


@respx.mock
async def test_find_recipes_and_get_recipe(gw2_client):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/recipes/search", params={"output": "46742"}).respond(json=[7319])
    respx.get(f"{API}/recipes/7319").respond(
        json={"id": 7319, "output_item_id": 46742,
              "disciplines": ["Weaponsmith"], "min_rating": 450,
              "ingredients": [{"item_id": 19685, "count": 50}]}
    )
    assert await gw2_client.find_recipes_for_item(46742) == [7319]
    recipe = await gw2_client.get_recipe(7319)
    assert recipe["min_rating"] == 450


@respx.mock
async def test_get_catalog_and_currencies_cached_by_build(gw2_client):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/colors", params={"ids": "all"}).respond(
        json=[{"id": 10, "name": "Sky"}]
    )
    respx.get(f"{API}/currencies", params={"ids": "all"}).respond(
        json=[{"id": 1, "name": "Coin"}]
    )
    assert (await gw2_client.get_catalog("dyes"))[0]["name"] == "Sky"
    assert (await gw2_client.get_currencies())[1]["name"] == "Coin"
    # cached: served again without hitting the route
    assert (await gw2_client.get_catalog("dyes"))[0]["name"] == "Sky"
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2api_client.py -v` — expect AttributeError on new methods.

- [ ] **Step 3: Implement** — in `src/gw2mcp/mcpserver/gw2api_client.py`, after `get_daily_fractals`:

```python
CATALOG_PATHS = {
    "dyes": "/colors",
    "minis": "/minis",
    "outfits": "/outfits",
    "gliders": "/gliders",
    "mounts": "/mounts/types",
    "home_nodes": "/home/nodes",
}
```

(place the constant at module top, near `_DAILY_FRACTALS_CATEGORY`) and on the class:

```python
    async def _get_bulk_static(
        self, path: str, ids: list[int], max_requests: int
    ) -> tuple[dict[int, dict], bool]:
        """Resolve many ids: per-id static cache first, then chunked bulk
        fetches of the misses (200/request). Returns (id -> entity,
        budget_exhausted)."""
        build = await self.get_build_id()
        out: dict[int, dict] = {}
        misses: list[int] = []
        for eid in dict.fromkeys(ids):
            cached = await self._cache.get("gw2_static", f"{path}:{eid}:b{build}")
            if cached is not None:
                out[eid] = cached
            else:
                misses.append(eid)
        requests_used = 0
        for i in range(0, len(misses), 200):
            if requests_used >= max_requests:
                return out, True
            chunk = misses[i : i + 200]
            try:
                fetched = await self._get(path, ids=",".join(map(str, chunk)))
            except Gw2ApiError:
                # all-unknown chunks 404; skip rather than fail the whole lookup
                requests_used += 1
                continue
            requests_used += 1
            for entity in fetched:
                out[entity["id"]] = entity
                await self._cache.set(
                    "gw2_static",
                    f"{path}:{entity['id']}:b{build}",
                    entity,
                    self._settings.gw2_static_ttl_s,
                )
        return out, False

    async def get_items_bulk(
        self, item_ids: list[int], max_requests: int = 7
    ) -> tuple[dict[int, dict], bool]:
        return await self._get_bulk_static("/items", item_ids, max_requests)

    async def get_achievements_bulk(
        self, ids: list[int], max_requests: int = 7
    ) -> tuple[dict[int, dict], bool]:
        return await self._get_bulk_static("/achievements", ids, max_requests)

    async def find_recipes_for_item(self, item_id: int) -> list[int]:
        build = await self.get_build_id()
        return await cached_call(
            self._cache,
            "gw2_static",
            f"/recipes/search:{item_id}:b{build}",
            self._settings.gw2_static_ttl_s,
            lambda: self._get("/recipes/search", output=item_id),
        )

    async def get_recipe(self, recipe_id: int) -> dict:
        return await self._get_static("/recipes", recipe_id)

    async def get_catalog(self, kind: str) -> list[dict]:
        path = CATALOG_PATHS[kind]
        build = await self.get_build_id()
        return await cached_call(
            self._cache,
            "gw2_catalog",
            f"{kind}:b{build}",
            self._settings.gw2_static_ttl_s,
            lambda: self._get(path, ids="all"),
        )

    async def get_currencies(self) -> dict[int, dict]:
        build = await self.get_build_id()
        rows = await cached_call(
            self._cache,
            "gw2_catalog",
            f"currencies:b{build}",
            self._settings.gw2_static_ttl_s,
            lambda: self._get("/currencies", ids="all"),
        )
        return {c["id"]: c for c in rows}
```

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_gw2api_client.py -v`.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2api_client.py tests/test_gw2api_client.py
git commit -m "feat: bulk id resolution, recipe lookup, unlock catalogs on GW2 client"
```

---

### Task 3: Public recipe tools

**Files:**
- Modify: `src/gw2mcp/mcpserver/gw2api_tools.py`
- Modify: `tests/test_mcp_server.py` (EXPECTED_TOOLS, line ~13)
- Test: `tests/test_mcp_server.py`

**Interfaces:**
- Consumes: Task 2 client methods; existing `_guard`, `holder`.
- Produces: MCP tools `find_recipes_for_item(item_id: int) -> dict`, `get_recipe(recipe_id: int) -> dict`.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_mcp_server.py`, and add `"find_recipes_for_item", "get_recipe"` to `EXPECTED_TOOLS`:

```python
GW2_API = "https://api.guildwars2.com/v2"


@respx.mock
async def test_recipe_tools_roundtrip(server_deps):
    respx.get(f"{GW2_API}/build").respond(json={"id": 155000})
    respx.get(f"{GW2_API}/recipes/search", params={"output": "46742"}).respond(json=[7319])
    respx.get(f"{GW2_API}/recipes/7319").respond(
        json={"id": 7319, "output_item_id": 46742, "disciplines": ["Weaponsmith"],
              "min_rating": 450, "ingredients": [{"item_id": 19685, "count": 50}]}
    )
    respx.get(f"{GW2_API}/items", params={"ids": "19685,46742"}).respond(
        json=[{"id": 19685, "name": "Mithril Ingot"}, {"id": 46742, "name": "Spiritwood Plank"}]
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        found = await client.call_tool("find_recipes_for_item", {"item_id": 46742})
        assert found.data["recipe_ids"] == [7319]
        recipe = await client.call_tool("get_recipe", {"recipe_id": 7319})
    assert recipe.data["output_item"]["name"] == "Spiritwood Plank"
    assert recipe.data["ingredients"][0] == {"item_id": 19685, "name": "Mithril Ingot", "count": 50}
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_mcp_server.py -v` — `test_all_tools_registered` and the new test fail.

- [ ] **Step 3: Implement** — append inside `register_gw2api_tools` in `src/gw2mcp/mcpserver/gw2api_tools.py`:

```python
    @mcp.tool
    async def find_recipes_for_item(item_id: int) -> dict:
        """Find crafting recipe ids that PRODUCE the given item id.

        Use after search_items: item ids and recipe ids are different id
        spaces. Follow up with get_recipe for ingredients, and
        my_unlocks(kind="recipes", check_ids=[...]) to see if the user has
        learned a recipe. Empty recipe_ids means the item is not craftable.
        """
        deps = await holder.get()
        recipe_ids = await _guard(deps.gw2.find_recipes_for_item(item_id))
        return {"item_id": item_id, "recipe_ids": recipe_ids}

    @mcp.tool
    async def get_recipe(recipe_id: int) -> dict:
        """Fetch a crafting recipe by recipe id: disciplines, required
        rating, output item, and ingredients (item ids resolved to names).
        """
        deps = await holder.get()
        recipe = await _guard(deps.gw2.get_recipe(recipe_id))
        ingredient_ids = [i["item_id"] for i in recipe.get("ingredients", [])]
        wanted = ingredient_ids + [recipe.get("output_item_id")]
        items, _ = await _guard(deps.gw2.get_items_bulk([i for i in wanted if i]))
        out_id = recipe.get("output_item_id")
        return {
            "recipe_id": recipe["id"],
            "disciplines": recipe.get("disciplines", []),
            "min_rating": recipe.get("min_rating"),
            "output_item": {
                "item_id": out_id,
                "name": items.get(out_id, {}).get("name"),
                "count": recipe.get("output_item_count", 1),
            },
            "ingredients": [
                {
                    "item_id": i["item_id"],
                    "name": items.get(i["item_id"], {}).get("name"),
                    "count": i["count"],
                }
                for i in recipe.get("ingredients", [])
            ],
        }
```

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_mcp_server.py -v`.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2api_tools.py tests/test_mcp_server.py
git commit -m "feat: public find_recipes_for_item + get_recipe tools"
```

---

### Task 4: In-memory TTL cache for private account data

**Files:**
- Create: `src/gw2mcp/mcpserver/gw2account_client.py` (cache class only in this task)
- Test: `tests/test_gw2account_client.py` (new)

**Interfaces:**
- Produces: `class MemoryTtlCache` with `get(key: tuple) -> Any | None`, `set(key: tuple, value, ttl_s: float) -> None`, `invalidate_person(person_id: str) -> None`, `delete(key: tuple) -> None`. Keys are tuples whose first element is `person_id`. Constructor takes `now: Callable[[], float] = time.monotonic` for test clock injection.

- [ ] **Step 1: Write the failing tests** — create `tests/test_gw2account_client.py`:

```python
"""Authenticated GW2 account client: in-memory cache, error taxonomy, tokeninfo."""

from __future__ import annotations

from gw2mcp.mcpserver.gw2account_client import MemoryTtlCache


def test_memory_ttl_cache_roundtrip_and_expiry():
    clock = {"t": 100.0}
    cache = MemoryTtlCache(now=lambda: clock["t"])
    cache.set(("p1", "/account/bank", ()), [1, 2], ttl_s=60)
    assert cache.get(("p1", "/account/bank", ())) == [1, 2]
    clock["t"] = 161.0
    assert cache.get(("p1", "/account/bank", ())) is None


def test_memory_ttl_cache_person_isolation_and_invalidation():
    cache = MemoryTtlCache()
    cache.set(("p1", "/account/bank", ()), "a", ttl_s=60)
    cache.set(("p2", "/account/bank", ()), "b", ttl_s=60)
    assert cache.get(("p2", "/account/bank", ())) == "b"
    cache.invalidate_person("p1")
    assert cache.get(("p1", "/account/bank", ())) is None
    assert cache.get(("p2", "/account/bank", ())) == "b"


def test_memory_ttl_cache_delete():
    cache = MemoryTtlCache()
    cache.set(("p1", "/tokeninfo", ()), {"permissions": []}, ttl_s=300)
    cache.delete(("p1", "/tokeninfo", ()))
    assert cache.get(("p1", "/tokeninfo", ())) is None
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_client.py -v` — ModuleNotFoundError.

- [ ] **Step 3: Implement** — create `src/gw2mcp/mcpserver/gw2account_client.py`:

```python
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
```

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_gw2account_client.py -v`.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_client.py tests/test_gw2account_client.py
git commit -m "feat: in-memory TTL cache for private GW2 account data"
```

---

### Task 5: Gw2AccountClient — authenticated fetch, error taxonomy, tokeninfo

**Files:**
- Modify: `src/gw2mcp/mcpserver/gw2account_client.py`
- Modify: `src/gw2mcp/mcpserver/deps.py` (ServerDeps field + build)
- Modify: `tests/conftest.py` (`server_deps` fixture + new `gw2account_client` fixture)
- Test: `tests/test_gw2account_client.py`

**Interfaces:**
- Consumes: Task 1 settings, Task 4 `MemoryTtlCache`.
- Produces:
  - Exceptions: `Gw2AccountError(Exception)`, `Gw2AccountAuthError(Gw2AccountError)`, `Gw2AccountNotFound(Gw2AccountError)`, `Gw2AccountPermissionError(Gw2AccountError)` with `.text: str`, `Gw2AccountRateLimited(Gw2AccountError)` with `.retry_after_s: float`.
  - `class Gw2AccountClient(http: httpx.AsyncClient, settings: Settings)` with:
    - `async def get(self, person_id: str, key: str, path: str, *, ttl_s: float | None = None, **params) -> Any`
    - `async def tokeninfo(self, person_id: str, key: str) -> dict`
    - `def invalidate_person(self, person_id: str) -> None`
    - `def invalidate_tokeninfo(self, person_id: str) -> None`
  - `ServerDeps.gw2account: Gw2AccountClient`; conftest `server_deps` includes it.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_gw2account_client.py`:

```python
import httpx
import pytest
import respx

from gw2mcp.mcpserver.gw2account_client import (
    Gw2AccountAuthError,
    Gw2AccountClient,
    Gw2AccountError,
    Gw2AccountNotFound,
    Gw2AccountPermissionError,
    Gw2AccountRateLimited,
)

API = "https://api.guildwars2.com/v2"


@pytest.fixture
def account_client(http_client, settings) -> Gw2AccountClient:
    return Gw2AccountClient(http_client, settings)


@respx.mock
async def test_get_sends_bearer_and_caches(account_client):
    route = respx.get(f"{API}/account/wallet").respond(json=[{"id": 1, "value": 5}])
    data = await account_client.get("p1", "SECRET-KEY", "/account/wallet")
    assert data == [{"id": 1, "value": 5}]
    assert route.calls[0].request.headers["Authorization"] == "Bearer SECRET-KEY"
    await account_client.get("p1", "SECRET-KEY", "/account/wallet")
    assert route.call_count == 1  # second call cached


@respx.mock
async def test_cache_is_per_person(account_client):
    route = respx.get(f"{API}/account/wallet").respond(json=[])
    await account_client.get("p1", "K1", "/account/wallet")
    await account_client.get("p2", "K2", "/account/wallet")
    assert route.call_count == 2


@respx.mock
async def test_error_taxonomy(account_client):
    respx.get(f"{API}/account/bank").respond(status_code=401)
    with pytest.raises(Gw2AccountAuthError):
        await account_client.get("p1", "BAD", "/account/bank")

    respx.get(f"{API}/account/materials").respond(
        status_code=403, json={"text": "requires scope inventories"}
    )
    with pytest.raises(Gw2AccountPermissionError) as perm:
        await account_client.get("p1", "K", "/account/materials")
    assert perm.value.text == "requires scope inventories"

    respx.get(f"{API}/characters/Nope").respond(status_code=404)
    with pytest.raises(Gw2AccountNotFound):
        await account_client.get("p1", "K", "/characters/Nope")

    respx.get(f"{API}/account/dyes").respond(
        status_code=429, headers={"Retry-After": "30"}
    )
    with pytest.raises(Gw2AccountRateLimited) as rl:
        await account_client.get("p1", "K", "/account/dyes")
    assert rl.value.retry_after_s == 30.0

    respx.get(f"{API}/account").respond(status_code=503)
    with pytest.raises(Gw2AccountError):
        await account_client.get("p1", "K", "/account")


@respx.mock
async def test_errors_are_not_cached(account_client):
    route = respx.get(f"{API}/account").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"name": "A.1234"})]
    )
    with pytest.raises(Gw2AccountError):
        await account_client.get("p1", "K", "/account")
    assert (await account_client.get("p1", "K", "/account"))["name"] == "A.1234"
    assert route.call_count == 2


@respx.mock
async def test_tokeninfo_cached_and_invalidatable(account_client):
    route = respx.get(f"{API}/tokeninfo").respond(
        json={"id": "x", "name": "gw2mcp", "permissions": ["account", "wallet"]}
    )
    info = await account_client.tokeninfo("p1", "K")
    assert info["permissions"] == ["account", "wallet"]
    await account_client.tokeninfo("p1", "K")
    assert route.call_count == 1
    account_client.invalidate_tokeninfo("p1")
    await account_client.tokeninfo("p1", "K")
    assert route.call_count == 2
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_client.py -v` — ImportError on new names.

- [ ] **Step 3: Implement** — append to `src/gw2mcp/mcpserver/gw2account_client.py` (add `import httpx` and `from gw2mcp.common.settings import Settings` to imports):

```python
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
            except Exception:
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
```

Wire into `src/gw2mcp/mcpserver/deps.py`: import `Gw2AccountClient`, add field `gw2account: Gw2AccountClient` to `ServerDeps`, and in `build` add `gw2account = Gw2AccountClient(http, settings)` and pass `gw2account=gw2account`. In `tests/conftest.py` add:

```python
from gw2mcp.mcpserver.gw2account_client import Gw2AccountClient


@pytest.fixture
def gw2account_client(http_client, settings) -> Gw2AccountClient:
    return Gw2AccountClient(http_client, settings)
```

and extend the `server_deps` fixture to take and pass `gw2account=gw2account_client`.

- [ ] **Step 4: Run full suite to verify pass and no regressions** — `uv run pytest -x -q`.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_client.py src/gw2mcp/mcpserver/deps.py tests/conftest.py tests/test_gw2account_client.py
git commit -m "feat: authenticated Gw2AccountClient with error taxonomy + tokeninfo cache"
```

---

### Task 6: Identity propagation — spike, contextvar, executor lifecycle

> **Outcome: fallback taken (spike FAILED).** Steps 3–7 below describe the
> contextvar path, which was never implemented — the spike in Step 1 failed
> (fastmcp's in-memory transport spawns the server session task at
> `Client.__aenter__`, before a per-call contextvar `.set()` could take
> effect). The actual mechanism is the meta/`trust_caller_identity` fallback
> sketched in Step 2's "If the spike FAILS" paragraph; see
> `docs/superpowers/specs/2026-07-27-gw2-account-api-design.md` ("Identity
> resolution") and `src/gw2mcp/mcpserver/person_context.py` for what was
> actually built and shipped.

**Files:**
- Create: `src/gw2mcp/mcpserver/person_context.py`
- Modify: `src/gw2mcp/agent/toolcall.py`
- Test: `tests/test_person_context.py` (new)

**Interfaces:**
- Produces: `current_person_id: ContextVar[str | None]` in `person_context.py`; `AgentToolExecutor.execute` sets/resets it around `call_tool`.
- **Spike first:** contextvars may NOT propagate through fastmcp's in-memory transport if the server session task is spawned at `Client.__aenter__` (context is copied at task creation, not at call time). Step 1 settles this empirically before anything depends on it.

- [ ] **Step 1: Write the spike test** — create `tests/test_person_context.py`:

```python
"""Trusted in-process identity: contextvar propagation through the executor
and (spike) through the fastmcp in-memory transport."""

from __future__ import annotations

import asyncio

from fastmcp import Client, FastMCP

from gw2mcp.mcpserver.person_context import current_person_id


async def test_spike_contextvar_crosses_inmemory_transport():
    """DECISION TEST (spec: identity resolution). If this passes, the
    contextvar design works end to end. If it FAILS, implement the fallback
    documented in this task's notes and delete this test's skip."""
    mcp = FastMCP("probe")

    @mcp.tool
    async def whoami() -> dict:
        return {"person_id": current_person_id.get()}

    async with Client(mcp) as client:
        token = current_person_id.set("person-42")
        try:
            result = await client.call_tool("whoami", {})
        finally:
            current_person_id.reset(token)
    assert result.data["person_id"] == "person-42"
```

- [ ] **Step 2: Create the contextvar module and run the spike** — create `src/gw2mcp/mcpserver/person_context.py`:

```python
"""Per-call person identity for the in-process trusted path.

Set by the agent's tool executor (same process as the in-memory MCP server);
read by account tools. Never derived from LLM input, never spoofable by
remote callers (spec: identity resolution).
"""

from __future__ import annotations

from contextvars import ContextVar

current_person_id: ContextVar[str | None] = ContextVar("current_person_id", default=None)
```

Run: `uv run pytest tests/test_person_context.py -v`.

**If the spike PASSES:** continue with Step 3 (contextvar is the mechanism).

**If the spike FAILS** (person_id arrives as None): the in-memory transport does not share the caller's context. Fallback: (a) in `mcp_client.py`, `AgentMcpClient.call_tool` grows an optional `person_id: str | None = None` parameter and passes it as MCP request metadata (`meta={"gw2mcp_person_id": person_id}` on fastmcp's `call_tool`); (b) `create_server` grows a keyword `trust_caller_identity: bool = False`, set to `True` ONLY by `build_client_factory`'s in-memory branch (`create_server(trust_caller_identity=True)`); (c) account tools read the meta value via fastmcp's request context **only when** the server was built with `trust_caller_identity=True`, else ignore it. HTTP/stdio entrypoints never set the flag, so remote callers cannot spoof identity. Adapt this task's remaining steps and Task 7's `_person_id` accordingly, and update the spec's identity section in the same commit.

- [ ] **Step 3: Write the failing executor tests** — append to `tests/test_person_context.py`:

```python
from gw2mcp.agent.toolcall import AgentToolExecutor
from gw2mcp.agent.types import RunTrace, ToolCall, UserContext


class ProbeClient:
    """Fake AgentMcpClient capturing the contextvar visible inside call_tool."""

    def __init__(self, delay_s: float = 0.0, raise_exc: bool = False) -> None:
        self.seen: list[str | None] = []
        self._delay_s = delay_s
        self._raise = raise_exc

    async def call_tool(self, name: str, arguments: dict) -> str:
        await asyncio.sleep(self._delay_s)
        self.seen.append(current_person_id.get())
        if self._raise:
            raise RuntimeError("boom")
        return "{}"


def _executor(client, person_id: str | None) -> AgentToolExecutor:
    return AgentToolExecutor(
        client, RunTrace(question="q", model_id="m"), UserContext(person_id=person_id)
    )


async def test_executor_sets_person_for_call():
    client = ProbeClient()
    await _executor(client, "person-1").execute(ToolCall(id="1", name="t", arguments={}))
    assert client.seen == ["person-1"]
    assert current_person_id.get() is None  # reset after the call


async def test_executor_resets_on_tool_exception():
    client = ProbeClient(raise_exc=True)
    result = await _executor(client, "person-1").execute(
        ToolCall(id="1", name="t", arguments={})
    )
    assert result.is_error
    assert current_person_id.get() is None


async def test_parallel_executors_are_isolated():
    a, b = ProbeClient(delay_s=0.01), ProbeClient(delay_s=0.01)
    await asyncio.gather(
        _executor(a, "person-a").execute(ToolCall(id="1", name="t", arguments={})),
        _executor(b, "person-b").execute(ToolCall(id="2", name="t", arguments={})),
    )
    assert a.seen == ["person-a"] and b.seen == ["person-b"]


async def test_no_person_yields_none():
    client = ProbeClient()
    await _executor(client, None).execute(ToolCall(id="1", name="t", arguments={}))
    assert client.seen == [None]
```

- [ ] **Step 4: Run to verify failure** — `uv run pytest tests/test_person_context.py -v` — executor tests fail (`seen == [None]` where a person was expected).

- [ ] **Step 5: Implement the executor lifecycle** — in `src/gw2mcp/agent/toolcall.py`, add import `from gw2mcp.mcpserver.person_context import current_person_id`, then replace the try/except around `call_tool` inside `execute` (keep everything else identical):

```python
        start = time.monotonic()
        token = current_person_id.set(self._user.person_id)
        try:
            content = await self._client.call_tool(call.name, args)
            is_error = False
        except Exception as exc:
            content = json.dumps({"error": str(exc)})
            is_error = True
        finally:
            current_person_id.reset(token)
        duration_ms = int((time.monotonic() - start) * 1000)
```

Also update the module docstring's "inert v2 seam" sentence to say the account identity now flows via `person_context.current_person_id` (the `PERSONALIZED_TOOLS` seam stays as-is).

- [ ] **Step 6: Run to verify pass** — `uv run pytest tests/test_person_context.py tests/test_agent_core.py -v` (agent-core tests guard against regressions in the executor).

- [ ] **Step 7: Commit**

```bash
git add src/gw2mcp/mcpserver/person_context.py src/gw2mcp/agent/toolcall.py tests/test_person_context.py
git commit -m "feat: per-call person identity contextvar set by agent tool executor"
```

---

### Task 7: Scope registry, identity resolution, shared account-tool plumbing

**Files:**
- Create: `src/gw2mcp/mcpserver/gw2account_tools.py` (plumbing only; tools come in Tasks 8–12)
- Test: `tests/test_gw2account_tools.py` (new)

**Interfaces:**
- Consumes: `person_context.person_id_from_meta` + `TRUSTED_PERSON_META_KEY`, `persons.get_gw2_key`, `decrypt_gw2_key`, `Gw2AccountClient` + exceptions, `get_access_token` + `get_context` (fastmcp), `ToolError`. (`current_person_id`/`ContextVar` no longer exists — Task 6's spike disproved that mechanism; see Task 6's outcome note.)
- Produces (all in `gw2account_tools.py`):
  - `MAX_ENTRIES = 100`, `MAX_IDS = 50`, `MAX_RESOLUTION_REQUESTS = 7`
  - `REQUIRED_SCOPES: dict[tuple[str, str], list[frozenset[str]]]`
  - `def missing_scopes(required: list[frozenset[str]], granted: frozenset[str]) -> list[str]`
  - `@dataclass AccountCtx(person_id: str, key: str, permissions: frozenset[str] | None)`
  - `async def _person_id(deps) -> str | None`
  - `async def _resolve_account(deps, tool: str, section: str) -> AccountCtx | dict`
  - `async def _fetch(deps, ctx, path, **params) -> tuple[Any, dict | None]` — (data, refusal-dict)
  - `def _account_action(settings, msg: str) -> str`
  - `def register_gw2account_tools(mcp, holder) -> None` (empty body for now, just `pass` after the signature line is NOT allowed — register nothing yet by leaving the function containing only a docstring)
- Later tasks call `_resolve_account(deps, TOOL, section)` then `_fetch`; tests monkeypatch `gw2account_tools._person_id` to inject identity (mechanism-independent).

- [ ] **Step 1: Write the failing tests** — create `tests/test_gw2account_tools.py`:

```python
"""Account tool plumbing: scope registry, identity/key resolution, refusals."""

from __future__ import annotations

import pytest
import respx
from cryptography.fernet import Fernet

from gw2mcp.auth.crypto import encrypt_gw2_key
from gw2mcp.mcpserver import gw2account_tools as gat

API = "https://api.guildwars2.com/v2"


def test_missing_scopes():
    req = [frozenset({"account", "wallet"})]
    assert gat.missing_scopes(req, frozenset({"account", "wallet"})) == []
    assert gat.missing_scopes(req, frozenset({"account"})) == ["wallet"]
    # any-of alternatives (equipment): satisfied by either set
    alt = [
        frozenset({"account", "characters", "inventories"}),
        frozenset({"account", "characters", "builds"}),
    ]
    assert gat.missing_scopes(alt, frozenset({"account", "characters", "builds"})) == []
    # closest alternative reported when neither satisfied
    assert gat.missing_scopes(alt, frozenset({"account", "characters"})) in (
        ["inventories"], ["builds"]
    )


def test_registry_covers_every_operation():
    tools = {t for t, _ in gat.REQUIRED_SCOPES}
    assert tools == {"my_account", "my_storage", "my_characters", "my_unlocks", "my_progress"}
    for scopes in gat.REQUIRED_SCOPES.values():
        for alt in scopes:
            assert "account" in alt  # baseline everywhere


class FakeKeyPool:
    """persons.get_gw2_key / get_or_create_by_workos_id surface."""

    def __init__(self, ciphertext: bytes | None) -> None:
        self.ciphertext = ciphertext

    async def fetchrow(self, query, *args):
        if "gw2_api_key_ciphertext as ciphertext" in query:
            return {"ciphertext": self.ciphertext}
        if "insert into persons" in query:
            return {"person_id": "person-oauth", "tier": "linked"}
        raise AssertionError(f"unexpected query: {query}")


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def account_deps(server_deps, fernet_key):
    server_deps.settings.gw2_key_encryption_key = fernet_key
    server_deps.settings.public_base_url = "https://gw2.example.com"
    server_deps.pool = FakeKeyPool(encrypt_gw2_key(fernet_key, "REAL-KEY"))
    return server_deps


@pytest.fixture
def as_person(monkeypatch):
    async def fake_person(_deps):
        return "person-1"

    monkeypatch.setattr(gat, "_person_id", fake_person)


async def test_resolve_no_identity(server_deps):
    result = await gat._resolve_account(server_deps, "my_account", "overview")
    assert isinstance(result, dict)
    assert "account" in result["note"].lower() or "hosted" in result["note"].lower()


async def test_resolve_no_key(account_deps, as_person):
    account_deps.pool = FakeKeyPool(None)
    result = await gat._resolve_account(account_deps, "my_account", "overview")
    assert result["gw2_key_stored"] is False
    assert "https://gw2.example.com/account" in result["action"]


@respx.mock
async def test_resolve_missing_permissions(account_deps, as_person):
    respx.get(f"{API}/tokeninfo").respond(
        json={"id": "x", "name": "k", "permissions": ["account"]}
    )
    result = await gat._resolve_account(account_deps, "my_account", "wallet")
    assert result["missing_permissions"] == ["wallet"]
    assert "https://gw2.example.com/account" in result["action"]


@respx.mock
async def test_resolve_happy_path(account_deps, as_person):
    respx.get(f"{API}/tokeninfo").respond(
        json={"id": "x", "name": "k", "permissions": ["account", "wallet"]}
    )
    ctx = await gat._resolve_account(account_deps, "my_account", "wallet")
    assert isinstance(ctx, gat.AccountCtx)
    assert ctx.key == "REAL-KEY"


@respx.mock
async def test_resolve_tokeninfo_down_skips_precheck(account_deps, as_person):
    respx.get(f"{API}/tokeninfo").respond(status_code=503)
    ctx = await gat._resolve_account(account_deps, "my_account", "wallet")
    assert isinstance(ctx, gat.AccountCtx)
    assert ctx.permissions is None  # precheck skipped; 403 fallback will catch


@respx.mock
async def test_fetch_maps_auth_and_permission_errors(account_deps, as_person):
    ctx = gat.AccountCtx(person_id="person-1", key="REAL-KEY", permissions=None)
    respx.get(f"{API}/account/bank").respond(status_code=401)
    data, refusal = await gat._fetch(account_deps, ctx, "/account/bank")
    assert data is None and refusal["gw2_key_invalid"] is True

    respx.get(f"{API}/account/materials").respond(
        status_code=403, json={"text": "requires scope inventories"}
    )
    data, refusal = await gat._fetch(account_deps, ctx, "/account/materials")
    assert data is None and "inventories" in refusal["detail"]


@respx.mock
async def test_fetch_rate_limit_and_5xx_raise_toolerror(account_deps, as_person):
    from fastmcp.exceptions import ToolError

    ctx = gat.AccountCtx(person_id="person-1", key="REAL-KEY", permissions=None)
    respx.get(f"{API}/account/dyes").respond(status_code=429, headers={"Retry-After": "30"})
    with pytest.raises(ToolError, match="30"):
        await gat._fetch(account_deps, ctx, "/account/dyes")

    respx.get(f"{API}/account").respond(status_code=503)
    with pytest.raises(ToolError, match="unavailable|error"):
        await gat._fetch(account_deps, ctx, "/account")
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_tools.py -v` — ModuleNotFoundError.

- [ ] **Step 3: Implement** — create `src/gw2mcp/mcpserver/gw2account_tools.py`:

```python
"""Grouped MCP tools over the authenticated GW2 API (per-user keys).

Identity comes from the OAuth access token (hosted HTTP clients) or the
in-process trusted request-meta path (Discord bot, gw2mcp_person_id honored
only when the server was built with trust_caller_identity=True); never from
the LLM. Auth/key/permission failures return structured dicts the agent can
relay; upstream availability failures raise ToolError (spec: error
handling)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_context

from gw2mcp.auth import persons
from gw2mcp.auth.crypto import decrypt_gw2_key
from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.deps import DepsHolder
from gw2mcp.mcpserver.gw2account_client import (
    Gw2AccountAuthError,
    Gw2AccountError,
    Gw2AccountNotFound,
    Gw2AccountPermissionError,
    Gw2AccountRateLimited,
)
from gw2mcp.mcpserver.person_context import person_id_from_meta

MAX_ENTRIES = 100
MAX_IDS = 50
MAX_RESOLUTION_REQUESTS = 7  # + the 1 account call = 8 upstream max (spec)

_ACC = frozenset({"account"})

REQUIRED_SCOPES: dict[tuple[str, str], list[frozenset[str]]] = {
    ("my_account", "overview"): [_ACC],
    ("my_account", "wallet"): [_ACC | {"wallet"}],
    ("my_storage", "bank"): [_ACC | {"inventories"}],
    ("my_storage", "materials"): [_ACC | {"inventories"}],
    ("my_storage", "shared"): [_ACC | {"inventories"}],
    ("my_characters", "list"): [_ACC | {"characters"}],
    ("my_characters", "overview"): [_ACC | {"characters"}],
    ("my_characters", "crafting"): [_ACC | {"characters"}],
    ("my_characters", "inventory"): [_ACC | {"characters", "inventories"}],
    ("my_characters", "equipment"): [
        _ACC | {"characters", "inventories"},
        _ACC | {"characters", "builds"},
    ],
    ("my_unlocks", "recipes"): [_ACC | {"unlocks"}],
    ("my_unlocks", "dyes"): [_ACC | {"unlocks"}],
    ("my_unlocks", "skins"): [_ACC | {"unlocks"}],
    ("my_unlocks", "minis"): [_ACC | {"unlocks"}],
    ("my_unlocks", "outfits"): [_ACC | {"unlocks"}],
    ("my_unlocks", "gliders"): [_ACC | {"unlocks"}],
    ("my_unlocks", "mounts"): [_ACC | {"unlocks"}],
    ("my_unlocks", "home_nodes"): [_ACC | {"progression", "unlocks"}],
    ("my_progress", "achievements"): [_ACC | {"progression"}],
    ("my_progress", "masteries"): [_ACC | {"progression"}],
    ("my_progress", "raids"): [_ACC | {"progression"}],
    ("my_progress", "dungeons"): [_ACC | {"progression"}],
    ("my_progress", "worldbosses"): [_ACC | {"progression"}],
    ("my_progress", "mapchests"): [_ACC | {"progression"}],
    ("my_progress", "wizards_vault"): [_ACC | {"progression"}],
}


def missing_scopes(
    required: list[frozenset[str]], granted: frozenset[str]
) -> list[str]:
    """[] when any alternative is satisfied; else the smallest gap."""
    if any(req <= granted for req in required):
        return []
    best = min(required, key=lambda req: len(req - granted))
    return sorted(best - granted)


@dataclass
class AccountCtx:
    person_id: str
    key: str
    permissions: frozenset[str] | None  # None: tokeninfo unavailable, precheck skipped


def _account_action(settings: Settings, msg: str) -> str:
    base = settings.public_base_url.rstrip("/") if settings.public_base_url else ""
    url = f"{base}/account" if base else "the /account page (or Discord /setkey)"
    return f"{msg} at {url}. Never ask the user to paste the key into chat."


_NO_IDENTITY = {
    "account_access": False,
    "note": (
        "No user identity available on this connection — account features "
        "need the hosted (OAuth) server or the Discord bot."
    ),
}


async def _person_id(deps) -> str | None:
    token = get_access_token()
    if token is not None:
        sub = (token.claims or {}).get("sub")
        if not sub or deps.pool is None:
            return None
        person = await persons.get_or_create_by_workos_id(deps.pool, sub)
        return person.person_id
    # Trusted in-process path (Task 6 fallback): person_id rides as MCP
    # request metadata, honored only when this server instance was built
    # with trust_caller_identity=True (build_client_factory's in-memory
    # branch only — never HTTP/stdio). ctx.request_context is None before
    # the MCP session is established; guard rather than let that raise.
    ctx = get_context()
    meta = ctx.request_context.meta if ctx.request_context else None
    trusted = bool(getattr(ctx.fastmcp, "_gw2mcp_trust_caller_identity", False))
    return person_id_from_meta(meta, trusted)


async def _resolve_account(deps, tool: str, section: str) -> AccountCtx | dict:
    person_id = await _person_id(deps)
    if person_id is None or deps.pool is None:
        return dict(_NO_IDENTITY)
    ciphertext = await persons.get_gw2_key(deps.pool, person_id)
    key = (
        decrypt_gw2_key(deps.settings.gw2_key_encryption_key, ciphertext)
        if ciphertext
        else None
    )
    if key is None:
        return {
            "gw2_key_stored": False,
            "action": _account_action(
                deps.settings, "Ask the user to store a GW2 API key"
            ),
        }
    try:
        info = await deps.gw2account.tokeninfo(person_id, key)
        granted: frozenset[str] | None = frozenset(info.get("permissions", []))
    except Gw2AccountAuthError:
        return {
            "gw2_key_invalid": True,
            "action": _account_action(
                deps.settings, "The stored GW2 API key was rejected — save a fresh key"
            ),
        }
    except Gw2AccountError:
        granted = None  # precheck skipped; the 403 fallback in _fetch covers us
    if granted is not None:
        missing = missing_scopes(REQUIRED_SCOPES[(tool, section)], granted)
        if missing:
            return {
                "missing_permissions": missing,
                "action": _account_action(
                    deps.settings,
                    "The stored key lacks permission(s) "
                    f"{', '.join(missing)} — save a key with them enabled",
                ),
            }
    return AccountCtx(person_id=person_id, key=key, permissions=granted)


async def _fetch(deps, ctx: AccountCtx, path: str, **params: Any):
    """Authenticated GET returning (data, refusal_dict). Gw2AccountNotFound
    propagates (my_characters turns it into a name-suggestion result)."""
    try:
        return await deps.gw2account.get(ctx.person_id, ctx.key, path, **params), None
    except Gw2AccountAuthError:
        return None, {
            "gw2_key_invalid": True,
            "action": _account_action(
                deps.settings, "The stored GW2 API key was rejected — save a fresh key"
            ),
        }
    except Gw2AccountPermissionError as exc:
        deps.gw2account.invalidate_tokeninfo(ctx.person_id)
        return None, {
            "missing_permissions": None,
            "detail": exc.text or "the key lacks a required permission",
            "action": _account_action(
                deps.settings, "Save a key with the required permissions enabled"
            ),
        }
    except Gw2AccountNotFound:
        raise
    except Gw2AccountRateLimited as exc:
        raise ToolError(
            f"GW2 API rate limit — try again in {int(exc.retry_after_s)} seconds."
        ) from exc
    except Gw2AccountError as exc:
        raise ToolError(f"GW2 API unavailable — {exc}") from exc


def register_gw2account_tools(mcp: FastMCP, holder: DepsHolder) -> None:
    """Account tools land in Tasks 8-12; each task appends one @mcp.tool here."""
```

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_gw2account_tools.py -v`.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_tools.py tests/test_gw2account_tools.py
git commit -m "feat: scope registry + identity/key resolution for account tools"
```

---

### Task 8: `my_account` tool + server registration

**Files:**
- Modify: `src/gw2mcp/mcpserver/gw2account_tools.py`
- Modify: `src/gw2mcp/mcpserver/app.py` (import + `register_gw2account_tools(mcp, holder)` after `register_gw2api_tools`)
- Modify: `tests/test_mcp_server.py` (EXPECTED_TOOLS += `"my_account"`)
- Test: `tests/test_gw2account_tools.py`

**Interfaces:**
- Consumes: Task 7 plumbing; `deps.gw2.get_currencies()` (Task 2).
- Produces: MCP tool `my_account(section: Literal["overview", "wallet"]) -> dict`.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_gw2account_tools.py` (add `from fastmcp import Client` and `from gw2mcp.mcpserver.app import create_server` to imports). Tool-level tests go through the real server; identity is injected by monkeypatching `_person_id` (fixture `as_person` from Task 7):

```python
TOKENINFO_ALL = {
    "id": "x", "name": "k",
    "permissions": ["account", "wallet", "inventories", "characters",
                    "unlocks", "progression", "builds"],
}


@pytest.fixture
async def tool_client(account_deps, as_person):
    server = create_server(account_deps)
    async with Client(server) as client:
        yield client


@respx.mock
async def test_my_account_overview(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account").respond(
        json={"id": "guid", "name": "Player.1234", "world": 1001, "access": ["GuildWars2"]}
    )
    result = await tool_client.call_tool("my_account", {"section": "overview"})
    assert result.data["name"] == "Player.1234"


@respx.mock
async def test_my_account_wallet_resolves_currency_names(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/currencies", params={"ids": "all"}).respond(
        json=[{"id": 1, "name": "Coin"}, {"id": 2, "name": "Karma"}]
    )
    respx.get(f"{API}/account/wallet").respond(
        json=[{"id": 1, "value": 123456}, {"id": 2, "value": 500}]
    )
    result = await tool_client.call_tool("my_account", {"section": "wallet"})
    assert {"currency": "Coin", "value": 123456} in result.data["wallet"]


@respx.mock
async def test_my_account_no_key_is_actionable_not_error(account_deps, as_person):
    account_deps.pool = FakeKeyPool(None)
    server = create_server(account_deps)
    async with Client(server) as client:
        result = await client.call_tool("my_account", {"section": "overview"})
    assert result.data["gw2_key_stored"] is False
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_tools.py tests/test_mcp_server.py -v` — unknown tool `my_account`; EXPECTED_TOOLS mismatch.

- [ ] **Step 3: Implement** — body of `register_gw2account_tools`:

```python
    @mcp.tool
    async def my_account(section: str) -> dict:
        """The user's own GW2 account data (requires their stored API key).

        section="overview": account name, world, access, ranks.
        section="wallet": currency balances with names (coins: 10000 = 1 gold).
        If the result contains an "action" field, relay it to the user —
        it explains how to set up or fix their API key.
        """
        if section not in ("overview", "wallet"):
            raise ToolError('section must be "overview" or "wallet"')
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_account", section)
        if isinstance(ctx, dict):
            return ctx
        if section == "overview":
            data, refusal = await _fetch(deps, ctx, "/account")
            if refusal:
                return refusal
            data.pop("id", None)
            return {"account": data}
        data, refusal = await _fetch(deps, ctx, "/account/wallet")
        if refusal:
            return refusal
        currencies = await deps.gw2.get_currencies()
        return {
            "wallet": [
                {
                    "currency": currencies.get(row["id"], {}).get("name", f"currency {row['id']}"),
                    "value": row["value"],
                }
                for row in data
            ]
        }
```

In `src/gw2mcp/mcpserver/app.py`: `from gw2mcp.mcpserver.gw2account_tools import register_gw2account_tools` and call `register_gw2account_tools(mcp, holder)` right after `register_gw2api_tools(mcp, holder)`. Add `"my_account"` to `EXPECTED_TOOLS`.

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_gw2account_tools.py tests/test_mcp_server.py -v`.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_tools.py src/gw2mcp/mcpserver/app.py tests/test_gw2account_tools.py tests/test_mcp_server.py
git commit -m "feat: my_account tool (overview + wallet)"
```

---

### Task 9: Shaping helpers + `my_storage` tool

**Files:**
- Create: `src/gw2mcp/mcpserver/gw2account_shape.py`
- Modify: `src/gw2mcp/mcpserver/gw2account_tools.py`
- Modify: `tests/test_mcp_server.py` (EXPECTED_TOOLS += `"my_storage"`)
- Test: `tests/test_gw2account_shape.py` (new), `tests/test_gw2account_tools.py`

**Interfaces:**
- Consumes: `deps.gw2.get_items_bulk` (Task 2), Task 7 plumbing, `MAX_ENTRIES`.
- Produces (`gw2account_shape.py`):
  - `EQUIPMENT_METADATA_FIELDS = ("upgrades", "infusions", "stats", "skin", "charges")`
  - `def shape_slots(slots: list[dict | None], items: dict[int, dict], name_filter: str | None, max_entries: int = 100) -> dict` → `{"entries": [...], "truncated": bool}` — drops `None`/empty slots; entries WITHOUT any `EQUIPMENT_METADATA_FIELDS` key aggregate by `(id, binding, bound_to)` summing `count`; entries WITH metadata are preserved individually (metadata fields included); every entry carries `item_id`, `name` (or `"item <id>"` when unresolved), `count`.
  - `def shape_materials(rows: list[dict], items: dict[int, dict], name_filter: str | None, max_entries: int = 100) -> dict` — drops zero counts, same output shape.
- Produces (tools): MCP tool `my_storage(section: Literal["bank","materials","shared"], name_filter: str | None = None) -> dict`.

- [ ] **Step 1: Write the failing shaping tests** — create `tests/test_gw2account_shape.py`:

```python
"""Aggregation semantics: commodities sum, metadata-bearing entries survive."""

from __future__ import annotations

from gw2mcp.mcpserver.gw2account_shape import shape_materials, shape_slots

ITEMS = {19685: {"name": "Mithril Ingot"}, 30684: {"name": "Frostfang"}}


def test_commodities_aggregate_by_id_and_binding():
    slots = [
        None,
        {"id": 19685, "count": 250},
        {"id": 19685, "count": 100},
        {"id": 19685, "count": 5, "binding": "Account"},
    ]
    out = shape_slots(slots, ITEMS, None)
    by_key = {(e["item_id"], e.get("binding")): e["count"] for e in out["entries"]}
    assert by_key[(19685, None)] == 350
    assert by_key[(19685, "Account")] == 5
    assert out["truncated"] is False


def test_metadata_entries_preserved_individually():
    slots = [
        {"id": 30684, "count": 1, "upgrades": [24599], "binding": "Character"},
        {"id": 30684, "count": 1, "upgrades": [24555], "binding": "Character"},
    ]
    out = shape_slots(slots, ITEMS, None)
    assert len(out["entries"]) == 2
    assert out["entries"][0]["upgrades"] == [24599]


def test_name_filter_and_unresolved_names():
    slots = [{"id": 19685, "count": 1}, {"id": 99999, "count": 1}]
    out = shape_slots(slots, ITEMS, "mithril")
    assert [e["name"] for e in out["entries"]] == ["Mithril Ingot"]
    out_all = shape_slots(slots, ITEMS, None)
    assert "item 99999" in [e["name"] for e in out_all["entries"]]


def test_truncation_flag():
    slots = [{"id": 1000 + i, "count": 1} for i in range(150)]
    out = shape_slots(slots, {}, None, max_entries=100)
    assert len(out["entries"]) == 100 and out["truncated"] is True


def test_materials_drop_zero_counts():
    rows = [{"id": 19685, "category": 5, "count": 0}, {"id": 19685, "category": 5, "count": 77}]
    out = shape_materials(rows, ITEMS, None)
    assert out["entries"] == [
        {"item_id": 19685, "name": "Mithril Ingot", "count": 77}
    ]
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_shape.py -v` — ModuleNotFoundError.

- [ ] **Step 3: Implement shaping** — create `src/gw2mcp/mcpserver/gw2account_shape.py`:

```python
"""Response shaping for account inventories (spec: aggregation semantics).

Commodity stacks (no equipment metadata) aggregate by (item, binding);
metadata-bearing entries (upgrades, infusions, stats, skin, charges) are
preserved individually — merging them would misreport owned gear."""

from __future__ import annotations

from typing import Any

EQUIPMENT_METADATA_FIELDS = ("upgrades", "infusions", "stats", "skin", "charges")


def _name(items: dict[int, dict], item_id: int) -> str:
    return items.get(item_id, {}).get("name") or f"item {item_id}"


def _finish(entries: list[dict], name_filter: str | None, max_entries: int) -> dict:
    if name_filter:
        needle = name_filter.strip().lower()
        entries = [e for e in entries if needle in e["name"].lower()]
    truncated = len(entries) > max_entries
    out: dict[str, Any] = {"entries": entries[:max_entries], "truncated": truncated}
    if truncated:
        out["note"] = "Truncated — narrow with name_filter."
    return out


def shape_slots(
    slots: list[dict | None],
    items: dict[int, dict],
    name_filter: str | None,
    max_entries: int = 100,
) -> dict:
    aggregated: dict[tuple, dict] = {}
    kept: list[dict] = []
    for slot in slots:
        if not slot or not slot.get("count"):
            continue
        item_id = slot["id"]
        if any(f in slot for f in EQUIPMENT_METADATA_FIELDS):
            entry = {"item_id": item_id, "name": _name(items, item_id), "count": slot["count"]}
            for f in EQUIPMENT_METADATA_FIELDS + ("binding", "bound_to"):
                if f in slot:
                    entry[f] = slot[f]
            kept.append(entry)
            continue
        agg_key = (item_id, slot.get("binding"), slot.get("bound_to"))
        entry = aggregated.setdefault(
            agg_key,
            {"item_id": item_id, "name": _name(items, item_id), "count": 0},
        )
        if slot.get("binding") is not None:
            entry["binding"] = slot["binding"]
        entry["count"] += slot["count"]
    return _finish(list(aggregated.values()) + kept, name_filter, max_entries)


def shape_materials(
    rows: list[dict],
    items: dict[int, dict],
    name_filter: str | None,
    max_entries: int = 100,
) -> dict:
    entries = [
        {"item_id": r["id"], "name": _name(items, r["id"]), "count": r["count"]}
        for r in rows
        if r.get("count")
    ]
    return _finish(entries, name_filter, max_entries)
```

Run: `uv run pytest tests/test_gw2account_shape.py -v` — pass.

- [ ] **Step 4: Write the failing tool test** — append to `tests/test_gw2account_tools.py`:

```python
@respx.mock
async def test_my_storage_materials_resolves_and_filters(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/account/materials").respond(
        json=[{"id": 19685, "category": 5, "count": 77},
              {"id": 19700, "category": 5, "count": 0}]
    )
    respx.get(f"{API}/items", params={"ids": "19685"}).respond(
        json=[{"id": 19685, "name": "Mithril Ingot"}]
    )
    result = await tool_client.call_tool(
        "my_storage", {"section": "materials", "name_filter": "mithril"}
    )
    assert result.data["entries"] == [
        {"item_id": 19685, "name": "Mithril Ingot", "count": 77}
    ]
```

Run to verify failure: `uv run pytest tests/test_gw2account_tools.py -v` — unknown tool.

- [ ] **Step 5: Implement the tool** — append inside `register_gw2account_tools` (add `from gw2mcp.mcpserver.gw2account_shape import shape_materials, shape_slots` to module imports):

```python
    @mcp.tool
    async def my_storage(section: str, name_filter: str | None = None) -> dict:
        """The user's account-wide storage: bank, material storage, or shared
        inventory slots (requires their stored API key).

        Item stacks come back aggregated with names resolved; pass
        name_filter (substring) to narrow — responses cap at 100 entries.
        If the result contains an "action" field, relay it to the user.
        """
        paths = {
            "bank": "/account/bank",
            "materials": "/account/materials",
            "shared": "/account/inventory",
        }
        if section not in paths:
            raise ToolError('section must be "bank", "materials" or "shared"')
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_storage", section)
        if isinstance(ctx, dict):
            return ctx
        data, refusal = await _fetch(deps, ctx, paths[section])
        if refusal:
            return refusal
        rows = [r for r in data if r]
        ids = [r["id"] for r in rows]
        items, exhausted = await deps.gw2.get_items_bulk(
            ids, max_requests=MAX_RESOLUTION_REQUESTS
        )
        if section == "materials":
            out = shape_materials(rows, items, name_filter, MAX_ENTRIES)
        else:
            out = shape_slots(data, items, name_filter, MAX_ENTRIES)
        if exhausted:
            out["note"] = (
                out.get("note", "")
                + " Some item names unresolved (request budget) — ids shown raw."
            ).strip()
        return out
```

- [ ] **Step 6: Run to verify pass** — `uv run pytest tests/test_gw2account_tools.py tests/test_gw2account_shape.py tests/test_mcp_server.py -v` (remember EXPECTED_TOOLS += `"my_storage"`).

- [ ] **Step 7: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_shape.py src/gw2mcp/mcpserver/gw2account_tools.py tests/test_gw2account_shape.py tests/test_gw2account_tools.py tests/test_mcp_server.py
git commit -m "feat: my_storage tool with aggregation semantics + name filtering"
```

---

### Task 10: `my_characters` tool

**Files:**
- Modify: `src/gw2mcp/mcpserver/gw2account_tools.py`
- Modify: `tests/test_mcp_server.py` (EXPECTED_TOOLS += `"my_characters"`)
- Test: `tests/test_gw2account_tools.py`

**Interfaces:**
- Consumes: Task 7 plumbing, `shape_slots`, `Gw2AccountNotFound`, `urllib.parse.quote`.
- Produces: MCP tool `my_characters(section: str = "list", name: str | None = None, name_filter: str | None = None) -> dict`.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_gw2account_tools.py`:

```python
@respx.mock
async def test_my_characters_list_and_inventory(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/characters").respond(json=["Rytlock Jr", "Second Char"])
    respx.get(f"{API}/characters/Rytlock%20Jr/inventory").respond(
        json={"bags": [{"id": 9, "size": 4,
                        "inventory": [{"id": 19685, "count": 3}, None]}]}
    )
    respx.get(f"{API}/items", params={"ids": "19685"}).respond(
        json=[{"id": 19685, "name": "Mithril Ingot"}]
    )
    listing = await tool_client.call_tool("my_characters", {"section": "list"})
    assert listing.data["characters"] == ["Rytlock Jr", "Second Char"]
    inv = await tool_client.call_tool(
        "my_characters", {"section": "inventory", "name": "Rytlock Jr"}
    )
    assert inv.data["entries"] == [
        {"item_id": 19685, "name": "Mithril Ingot", "count": 3}
    ]


@respx.mock
async def test_my_characters_unknown_name_suggests(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/characters/Nope/core").respond(status_code=404)
    respx.get(f"{API}/characters").respond(json=["Rytlock Jr"])
    result = await tool_client.call_tool(
        "my_characters", {"section": "overview", "name": "Nope"}
    )
    assert result.data["characters"] == ["Rytlock Jr"]
    assert "no character named" in result.data["error"].lower()


async def test_my_characters_sections_requiring_name(tool_client):
    import pytest as _pytest

    with _pytest.raises(Exception, match="name"):
        await tool_client.call_tool("my_characters", {"section": "inventory"})
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_tools.py -v`.

- [ ] **Step 3: Implement** — append inside `register_gw2account_tools` (add `from urllib.parse import quote` to module imports):

```python
    @mcp.tool
    async def my_characters(
        section: str = "list", name: str | None = None, name_filter: str | None = None
    ) -> dict:
        """The user's characters (requires their stored API key).

        section="list" (no name needed): character names.
        With name: "overview" (core stats), "inventory" (bag contents,
        aggregated, name_filter supported), "equipment" (worn gear with
        upgrades/stats preserved), "crafting" (disciplines + ratings).
        If the result contains an "action" field, relay it to the user.
        """
        sections = ("list", "overview", "inventory", "equipment", "crafting")
        if section not in sections:
            raise ToolError(f"section must be one of {sections}")
        if section != "list" and not name:
            raise ToolError(f'section "{section}" requires a character name')
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_characters", section)
        if isinstance(ctx, dict):
            return ctx
        if section == "list":
            data, refusal = await _fetch(deps, ctx, "/characters")
            return refusal or {"characters": data}
        sub = {
            "overview": "core",
            "inventory": "inventory",
            "equipment": "equipment",
            "crafting": "crafting",
        }[section]
        try:
            data, refusal = await _fetch(
                deps, ctx, f"/characters/{quote(name, safe='')}/{sub}"
            )
        except Gw2AccountNotFound:
            names, refusal = await _fetch(deps, ctx, "/characters")
            return refusal or {
                "error": f"No character named {name!r} on this account.",
                "characters": names,
            }
        if refusal:
            return refusal
        if section == "overview":
            return {"character": data}
        if section == "crafting":
            return {"crafting": data.get("crafting", [])}
        if section == "inventory":
            slots = [
                slot
                for bag in data.get("bags") or []
                if bag
                for slot in bag.get("inventory", [])
            ]
            ids = [s["id"] for s in slots if s]
            items, exhausted = await deps.gw2.get_items_bulk(
                ids, max_requests=MAX_RESOLUTION_REQUESTS
            )
            out = shape_slots(slots, items, name_filter, MAX_ENTRIES)
            if exhausted:
                out["note"] = (
                    out.get("note", "")
                    + " Some item names unresolved (request budget)."
                ).strip()
            return out
        # equipment: preserve slot + metadata, resolve names
        gear = data.get("equipment", [])
        ids = [g["id"] for g in gear]
        items, _ = await deps.gw2.get_items_bulk(ids, max_requests=MAX_RESOLUTION_REQUESTS)
        return {
            "equipment": [
                {
                    "slot": g.get("slot") or g.get("location"),
                    "item_id": g["id"],
                    "name": items.get(g["id"], {}).get("name") or f"item {g['id']}",
                    **{
                        f: g[f]
                        for f in ("upgrades", "infusions", "stats", "skin", "binding", "tabs")
                        if f in g
                    },
                }
                for g in gear
            ]
        }
```

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_gw2account_tools.py tests/test_mcp_server.py -v` (EXPECTED_TOOLS += `"my_characters"`).

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_tools.py tests/test_gw2account_tools.py tests/test_mcp_server.py
git commit -m "feat: my_characters tool (list/overview/inventory/equipment/crafting)"
```

---

### Task 11: `my_unlocks` tool

**Files:**
- Modify: `src/gw2mcp/mcpserver/gw2account_tools.py`
- Modify: `tests/test_mcp_server.py` (EXPECTED_TOOLS += `"my_unlocks"`)
- Test: `tests/test_gw2account_tools.py`

**Interfaces:**
- Consumes: Task 7 plumbing; `deps.gw2.get_catalog(kind)` (Task 2); `MAX_IDS`, `MAX_ENTRIES`.
- Produces: MCP tool `my_unlocks(kind: str, name_filter: str | None = None, check_ids: list[int | str] | None = None, list_missing: bool = False) -> dict`. Module constants `UNLOCK_PATHS: dict[str, str]`, `BOUNDED_KINDS = frozenset({"dyes", "minis", "outfits", "gliders", "mounts", "home_nodes"})`.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_gw2account_tools.py`:

```python
@respx.mock
async def test_my_unlocks_default_counts_only(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account/skins").respond(json=list(range(1, 3001)))
    result = await tool_client.call_tool("my_unlocks", {"kind": "skins"})
    assert result.data == {
        "kind": "skins",
        "unlocked_count": 3000,
        "note": "Pass check_ids to test specific ids; skins does not support list_missing.",
    }


@respx.mock
async def test_my_unlocks_check_ids_membership(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account/recipes").respond(json=[7319, 8000])
    result = await tool_client.call_tool(
        "my_unlocks", {"kind": "recipes", "check_ids": [7319, 9999]}
    )
    assert result.data["results"] == {"7319": True, "9999": False}


@respx.mock
async def test_my_unlocks_string_ids_for_mounts(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account/mounts/types").respond(json=["raptor", "skyscale"])
    result = await tool_client.call_tool(
        "my_unlocks", {"kind": "mounts", "check_ids": ["skyscale", "griffon"]}
    )
    assert result.data["results"] == {"skyscale": True, "griffon": False}


@respx.mock
async def test_my_unlocks_list_missing_dyes(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/account/dyes").respond(json=[10])
    respx.get(f"{API}/colors", params={"ids": "all"}).respond(
        json=[{"id": 10, "name": "Sky"}, {"id": 11, "name": "Midnight Ice"}]
    )
    result = await tool_client.call_tool(
        "my_unlocks", {"kind": "dyes", "list_missing": True}
    )
    assert result.data["missing"] == [{"id": 11, "name": "Midnight Ice"}]


@respx.mock
async def test_my_unlocks_list_missing_unsupported_kind(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    result = await tool_client.call_tool(
        "my_unlocks", {"kind": "skins", "list_missing": True}
    )
    assert "not supported" in result.data["error"]


async def test_my_unlocks_too_many_check_ids(tool_client):
    import pytest as _pytest

    with _pytest.raises(Exception, match="50"):
        await tool_client.call_tool(
            "my_unlocks", {"kind": "recipes", "check_ids": list(range(51))}
        )
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_tools.py -v`.

- [ ] **Step 3: Implement** — module constants near `REQUIRED_SCOPES`:

```python
UNLOCK_PATHS = {
    "recipes": "/account/recipes",
    "dyes": "/account/dyes",
    "skins": "/account/skins",
    "minis": "/account/minis",
    "outfits": "/account/outfits",
    "gliders": "/account/gliders",
    "mounts": "/account/mounts/types",
    "home_nodes": "/account/home/nodes",
}
BOUNDED_KINDS = frozenset({"dyes", "minis", "outfits", "gliders", "mounts", "home_nodes"})
```

and inside `register_gw2account_tools`:

```python
    @mcp.tool
    async def my_unlocks(
        kind: str,
        name_filter: str | None = None,
        check_ids: list[int | str] | None = None,
        list_missing: bool = False,
    ) -> dict:
        """The user's unlocks (requires their stored API key). kinds: recipes,
        dyes, skins, minis, outfits, gliders, mounts, home_nodes.

        Default: unlocked count only. check_ids (max 50): membership test —
        the way to answer "does the user know recipe X / own skin Y?" (mounts
        and home_nodes use string ids). list_missing=true: locked entries
        with names — only for dyes/minis/outfits/gliders/mounts/home_nodes.
        If the result contains an "action" field, relay it to the user.
        """
        if kind not in UNLOCK_PATHS:
            raise ToolError(f"kind must be one of {sorted(UNLOCK_PATHS)}")
        if check_ids is not None and len(check_ids) > MAX_IDS:
            raise ToolError(f"check_ids accepts at most {MAX_IDS} ids")
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_unlocks", kind)
        if isinstance(ctx, dict):
            return ctx
        data, refusal = await _fetch(deps, ctx, UNLOCK_PATHS[kind])
        if refusal:
            return refusal
        unlocked = set(data)
        if check_ids is not None:
            return {
                "kind": kind,
                "results": {str(i): i in unlocked for i in check_ids},
            }
        if list_missing or name_filter:
            if kind not in BOUNDED_KINDS:
                return {
                    "kind": kind,
                    "unlocked_count": len(unlocked),
                    "error": (
                        f"list_missing/name_filter is not supported for {kind} "
                        "(catalog too large) — use check_ids instead."
                    ),
                }
            catalog = await deps.gw2.get_catalog(kind)
            def entry(c: dict | str) -> dict:
                if isinstance(c, str):
                    return {"id": c, "name": c}
                return {"id": c["id"], "name": c.get("name", str(c["id"]))}
            rows = [entry(c) for c in catalog]
            if name_filter:
                needle = name_filter.strip().lower()
                rows = [r for r in rows if needle in r["name"].lower()]
            out: dict = {"kind": kind, "unlocked_count": len(unlocked)}
            if list_missing:
                missing = [r for r in rows if r["id"] not in unlocked]
                out["missing"] = missing[:MAX_ENTRIES]
                out["truncated"] = len(missing) > MAX_ENTRIES
            else:
                owned = [r for r in rows if r["id"] in unlocked]
                out["unlocked"] = owned[:MAX_ENTRIES]
                out["truncated"] = len(owned) > MAX_ENTRIES
            return out
        supports = (
            f"{kind} does not support list_missing"
            if kind not in BOUNDED_KINDS
            else "pass list_missing=true for locked entries"
        )
        return {
            "kind": kind,
            "unlocked_count": len(unlocked),
            "note": f"Pass check_ids to test specific ids; {supports}.",
        }
```

Note the exact `note` strings must match the tests in Step 1 — adjust the tests' expected text to the implementation if you reword, keeping meaning.

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_gw2account_tools.py tests/test_mcp_server.py -v` (EXPECTED_TOOLS += `"my_unlocks"`).

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_tools.py tests/test_gw2account_tools.py tests/test_mcp_server.py
git commit -m "feat: my_unlocks tool (counts, membership checks, list_missing)"
```

---

### Task 12: `my_progress` tool

**Files:**
- Modify: `src/gw2mcp/mcpserver/gw2account_tools.py`
- Modify: `tests/test_mcp_server.py` (EXPECTED_TOOLS += `"my_progress"`)
- Test: `tests/test_gw2account_tools.py`

**Interfaces:**
- Consumes: Task 7 plumbing; `deps.gw2.get_achievements_bulk` (Task 2).
- Produces: MCP tool `my_progress(kind: str, achievement_ids: list[int] | None = None) -> dict`. Constant `PROGRESS_PATHS: dict[str, str]` (wizards_vault handled specially: two fetches, daily + weekly).

- [ ] **Step 1: Write the failing tests** — append to `tests/test_gw2account_tools.py`:

```python
@respx.mock
async def test_my_progress_achievements_requires_and_resolves_ids(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/account/achievements", params={"ids": "1840"}).respond(
        json=[{"id": 1840, "current": 3, "max": 8, "done": False}]
    )
    respx.get(f"{API}/achievements", params={"ids": "1840"}).respond(
        json=[{"id": 1840, "name": "Daily Completionist"}]
    )
    result = await tool_client.call_tool(
        "my_progress", {"kind": "achievements", "achievement_ids": [1840]}
    )
    assert result.data["achievements"] == [
        {"id": 1840, "name": "Daily Completionist", "current": 3, "max": 8, "done": False}
    ]


async def test_my_progress_achievements_without_ids_is_error(tool_client):
    import pytest as _pytest

    with _pytest.raises(Exception, match="achievement_ids"):
        await tool_client.call_tool("my_progress", {"kind": "achievements"})


@respx.mock
async def test_my_progress_raids_whole(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account/raids").respond(json=["gorseval", "sabetha"])
    result = await tool_client.call_tool("my_progress", {"kind": "raids"})
    assert result.data["cleared"] == ["gorseval", "sabetha"]


@respx.mock
async def test_my_progress_wizards_vault(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account/wizardsvault/daily").respond(
        json={"meta_progress_current": 2, "meta_progress_complete": 4, "objectives": []}
    )
    respx.get(f"{API}/account/wizardsvault/weekly").respond(
        json={"meta_progress_current": 1, "meta_progress_complete": 8, "objectives": []}
    )
    result = await tool_client.call_tool("my_progress", {"kind": "wizards_vault"})
    assert result.data["daily"]["meta_progress_current"] == 2
    assert result.data["weekly"]["meta_progress_complete"] == 8
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_gw2account_tools.py -v`.

- [ ] **Step 3: Implement** — constant near `UNLOCK_PATHS`:

```python
PROGRESS_PATHS = {
    "masteries": "/account/masteries",
    "raids": "/account/raids",
    "dungeons": "/account/dungeons",
    "worldbosses": "/account/worldbosses",
    "mapchests": "/account/mapchests",
}
```

and inside `register_gw2account_tools`:

```python
    @mcp.tool
    async def my_progress(
        kind: str, achievement_ids: list[int] | None = None
    ) -> dict:
        """The user's progression (requires their stored API key). kinds:
        achievements (requires achievement_ids, max 50 — find ids via the
        wiki or public tools first), masteries, raids, dungeons, worldbosses,
        mapchests, wizards_vault. raids/dungeons/worldbosses/mapchests list
        the encounters/chests cleared since their last reset. Note: the GW2
        API has no per-map/world completion percentage — use achievements.
        If the result contains an "action" field, relay it to the user.
        """
        kinds = set(PROGRESS_PATHS) | {"achievements", "wizards_vault"}
        if kind not in kinds:
            raise ToolError(f"kind must be one of {sorted(kinds)}")
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_progress", kind)
        if isinstance(ctx, dict):
            return ctx
        if kind == "achievements":
            if not achievement_ids:
                raise ToolError(
                    "kind=achievements requires achievement_ids (the full "
                    "account list is thousands of entries)"
                )
            if len(achievement_ids) > MAX_IDS:
                raise ToolError(f"achievement_ids accepts at most {MAX_IDS} ids")
            data, refusal = await _fetch(
                deps,
                ctx,
                "/account/achievements",
                ids=",".join(map(str, achievement_ids)),
            )
            if refusal:
                return refusal
            names, _ = await deps.gw2.get_achievements_bulk(
                achievement_ids, max_requests=MAX_RESOLUTION_REQUESTS
            )
            return {
                "achievements": [
                    {
                        "id": row["id"],
                        "name": names.get(row["id"], {}).get("name"),
                        **{
                            f: row[f]
                            for f in ("current", "max", "done", "repeated", "bits")
                            if f in row
                        },
                    }
                    for row in data
                ]
            }
        if kind == "wizards_vault":
            daily, refusal = await _fetch(deps, ctx, "/account/wizardsvault/daily")
            if refusal:
                return refusal
            weekly, refusal = await _fetch(deps, ctx, "/account/wizardsvault/weekly")
            return refusal or {"daily": daily, "weekly": weekly}
        data, refusal = await _fetch(deps, ctx, PROGRESS_PATHS[kind])
        if refusal:
            return refusal
        if kind in ("raids", "dungeons", "worldbosses", "mapchests"):
            return {"kind": kind, "cleared": data}
        return {"kind": kind, "data": data}
```

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/test_gw2account_tools.py tests/test_mcp_server.py -v` (EXPECTED_TOOLS += `"my_progress"`).

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/gw2account_tools.py tests/test_gw2account_tools.py tests/test_mcp_server.py
git commit -m "feat: my_progress tool (achievements/masteries/clears/wizards vault)"
```

---

### Task 13: `account_info` permissions, key-change invalidation, instructions, privacy assertion

**Files:**
- Modify: `src/gw2mcp/mcpserver/account_routes.py` (`account_info` tool ~line 329; `account_key` save handler ~line 318)
- Modify: `src/gw2mcp/mcpserver/app.py` (INSTRUCTIONS)
- Test: `tests/test_account_routes.py`, `tests/test_gw2account_tools.py`

**Interfaces:**
- Consumes: `deps.gw2account.tokeninfo` / `invalidate_person` (Task 5), `decrypt_gw2_key`.
- Produces: `account_info` result gains `"gw2_key_permissions": list[str] | None` (None + note when tokeninfo unavailable); key save/clear invalidates the person's account cache; INSTRUCTIONS mention account tools.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_account_routes.py` a permissions test using its existing OAuth-token fixtures (mirror the existing `account_info` test in that file — find it with `grep -n account_info tests/test_account_routes.py` — duplicate its setup, then):

```python
@respx.mock
async def test_account_info_reports_permissions(...existing fixtures...):
    respx.get("https://api.guildwars2.com/v2/tokeninfo").respond(
        json={"id": "x", "name": "k", "permissions": ["account", "wallet"]}
    )
    # ...existing token/session setup from the neighbouring account_info test...
    result = ...call account_info as the neighbouring test does...
    assert result["gw2_key_permissions"] == ["account", "wallet"]
```

(The exact fixture wiring must copy the file's existing `account_info` test — the OAuth token patching there is already solved; only the tokeninfo mock and the assertion are new. If no such test exists, test via `create_server` + `Client` with `monkeypatch` on `fastmcp.server.dependencies.get_access_token` following `tests/test_mcp_server.py`'s account_info test.)

Append to `tests/test_gw2account_tools.py` the privacy assertion:

```python
@respx.mock
async def test_account_data_never_hits_postgres_cache(tool_client, account_deps):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account").respond(json={"id": "g", "name": "P.1", "world": 1})
    await tool_client.call_tool("my_account", {"section": "overview"})
    # conftest InMemoryCacheRepo stands in for Postgres: no account namespace ever
    for namespace, _key in account_deps.cache.store:
        assert not namespace.startswith("gw2_account"), "private data in shared cache"
        assert "/account" not in _key, "private data in shared cache"
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_account_routes.py tests/test_gw2account_tools.py -v` — permissions assertion fails (`KeyError`).

- [ ] **Step 3: Implement** — in `account_info` (account_routes.py), after `key_stored = ...` inside the try block, add:

```python
            permissions: list[str] | None = None
            if key_stored:
                ciphertext = await persons.get_gw2_key(pool, person.person_id)
                plain = (
                    decrypt_gw2_key(s.gw2_key_encryption_key, ciphertext)
                    if ciphertext
                    else None
                )
                if plain:
                    try:
                        info = await deps.gw2account.tokeninfo(person.person_id, plain)
                        permissions = sorted(info.get("permissions", []))
                    except Exception:
                        permissions = None  # reported as unknown, not fatal
```

and add `"gw2_key_permissions": permissions,` to the returned dict (import `decrypt_gw2_key` alongside the existing `encrypt_gw2_key` import). In the `account_key` save handler, after each `persons.set_gw2_key(...)` call (both the clear and the save paths), add:

```python
            deps.gw2account.invalidate_person(person.person_id)
```

In `app.py`, replace the last INSTRUCTIONS sentence ("Users can store a GW2 API key for future account-aware features...") with:

```python
    " Users can store a GW2 API key via the /account web page to unlock "
    "account-aware tools (my_account, my_storage, my_characters, my_unlocks, "
    "my_progress) — answers from those tools are personal to the asking user. "
    "Call account_info for the URL, key status, and granted permissions; never "
    "ask users to paste API keys into the chat."
```

- [ ] **Step 4: Run the full suite** — `uv run pytest -q` — everything green.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/account_routes.py src/gw2mcp/mcpserver/app.py tests/test_account_routes.py tests/test_gw2account_tools.py
git commit -m "feat: account_info permissions, key-change cache invalidation, instructions"
```

---

### Task 14: Smoke-test documentation + spec sync

**Files:**
- Modify: `README.md` (after the existing account/auth section)
- Modify: `docs/superpowers/specs/2026-07-27-gw2-account-api-design.md` (only if Task 6 took the fallback path)

**Interfaces:** none — documentation only.

- [ ] **Step 1: Add a smoke-test section to README.md** (adapt placement to the file's existing structure):

```markdown
### Smoke-testing account tools

The REPL has no person identity, so account tools answer with setup
guidance there — that itself is the no-identity smoke test. Real-data
smoke tests (do NOT commit keys):

1. Discord path: `/setkey` with a real API key (all permissions), then
   `/ask what's in my material storage?` — expect real counts, ephemeral.
2. Hosted OAuth path: connect Claude to the hosted server, store a key at
   /account, then ask the same question.
3. Ask with a key lacking `inventories` — expect a message naming the
   missing permission, not an error.
```

- [ ] **Step 2: If Task 6 used the fallback**, update the spec's "Identity resolution" section to describe the meta + `trust_caller_identity` mechanism (one paragraph), keeping the security claims accurate. Skip if the contextvar spike passed.

- [ ] **Step 3: Run the full suite one final time** — `uv run pytest -q`.

- [ ] **Step 4: Commit**

```bash
git add README.md docs/superpowers/specs/2026-07-27-gw2-account-api-design.md
git commit -m "docs: account-tools smoke test guide"
```

---

## Plan Self-Review Notes (already applied)

- Spec coverage: every spec section maps to a task — recipes (T2/T3), retention (T4/T13 assertion), identity+lifecycle (T6), scope registry + error contract (T7), five tools (T8–T12), account_info + invalidation (T13), smoke tests (T14). The spec's "test every registry combination" is covered by `test_registry_covers_every_operation` plus per-tool scope-refusal tests; add rows there if you extend the registry.
- The `my_unlocks` note-string assertions are brittle by design (they pin user-facing copy); if copy changes, change test and tool together.
- `_fetch` deliberately re-raises `Gw2AccountNotFound` — only `my_characters` catches it; other paths surface it as `Gw2AccountError` would be wrong (404 on `/account/*` means API change — let it raise `ToolError`? No: it raises `Gw2AccountNotFound` uncaught → fastmcp wraps as generic error, acceptable and honest).
- Type consistency verified: `AccountCtx(person_id, key, permissions)`, `_fetch(deps, ctx, path, **params) -> (data, refusal)`, `get_items_bulk(ids, max_requests) -> (dict, bool)` used identically in T8–T12.
```
