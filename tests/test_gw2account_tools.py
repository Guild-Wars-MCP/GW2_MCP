"""Account tool plumbing: scope registry, identity/key resolution, refusals."""

from __future__ import annotations

import pytest
import respx
from cryptography.fernet import Fernet
from fastmcp import Client

from gw2mcp.auth.crypto import encrypt_gw2_key
from gw2mcp.mcpserver import gw2account_tools as gat
from gw2mcp.mcpserver.app import create_server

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


def test_account_action_fallback_omits_retired_setkey(settings):
    # public_base_url unset (the settings fixture's default) is exactly the
    # condition under which /setkey itself replies LINK_NOT_CONFIGURED — the
    # fallback text here must not point users at a dead end.
    action = gat._account_action(settings, "Ask the user to store a GW2 API key")
    assert "/account" in action
    assert "/setkey" not in action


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


PERSON_ID = "11111111-1111-1111-1111-111111111111"  # real person_ids are Postgres
# UUIDs (see get_or_create_by_workos_id/resolve_discord); persons.get_gw2_key
# does uuid.UUID(person_id) before querying, so the fake must be UUID-shaped.


@pytest.fixture
def as_person(monkeypatch):
    async def fake_person(_deps):
        return PERSON_ID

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


TOKENINFO_ALL = {
    "id": "x",
    "name": "k",
    "permissions": ["account", "wallet", "inventories", "characters", "unlocks", "progression", "builds"],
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


@respx.mock
async def test_my_unlocks_check_ids_wins_over_list_missing(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/account/skins").respond(json=[123, 456])
    result = await tool_client.call_tool(
        "my_unlocks", {"kind": "skins", "check_ids": [123], "list_missing": True}
    )
    assert result.data["results"] == {"123": True}


async def test_my_unlocks_too_many_check_ids(tool_client):
    import pytest as _pytest

    with _pytest.raises(Exception, match="50"):
        await tool_client.call_tool(
            "my_unlocks", {"kind": "recipes", "check_ids": list(range(51))}
        )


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


@respx.mock
async def test_my_progress_achievements_without_ids_is_error(tool_client):
    import pytest as _pytest

    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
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


@respx.mock
async def test_account_data_never_hits_postgres_cache(tool_client, account_deps):
    # my_storage materials resolves item names via the shared (Postgres)
    # cache, so this genuinely populates account_deps.cache — unlike
    # my_account overview, which writes nothing there and would make the
    # loop below vacuously true.
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/account/materials").respond(
        json=[{"id": 19685, "category": 5, "count": 77}]
    )
    respx.get(f"{API}/items", params={"ids": "19685"}).respond(
        json=[{"id": 19685, "name": "Mithril Ingot"}]
    )
    await tool_client.call_tool("my_storage", {"section": "materials"})
    # conftest InMemoryCacheRepo stands in for Postgres: it did get written
    # (build id, item names — public/static), but never with account data.
    assert account_deps.cache.store, "expected the shared cache to be non-empty"
    for namespace, _key in account_deps.cache.store:
        assert not namespace.startswith("gw2_account"), "private data in shared cache"
        assert "/account" not in _key, "private data in shared cache"


# --- Task 17: tool-argument bounds -----------------------------------------


@respx.mock
async def test_my_characters_name_over_limit_raises_before_http(tool_client):
    """No respx route is registered: if the bound check didn't fire before
    _resolve_account's tokeninfo call, the unmatched request would raise a
    respx error instead of the clean, generic ToolError asserted here."""
    with pytest.raises(Exception, match="too long"):
        await tool_client.call_tool(
            "my_characters",
            {"section": "overview", "name": "n" * (gat.MAX_CHAR_NAME_CHARS + 1)},
        )


@respx.mock
async def test_my_characters_name_at_limit_passes(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    name = "n" * gat.MAX_CHAR_NAME_CHARS
    respx.get(f"{API}/characters/{name}/core").respond(
        json={"name": name, "race": "Asura"}
    )
    result = await tool_client.call_tool(
        "my_characters", {"section": "overview", "name": name}
    )
    assert result.data["character"]["race"] == "Asura"


@respx.mock
async def test_my_storage_name_filter_over_limit_raises_before_http(tool_client):
    with pytest.raises(Exception, match="too long"):
        await tool_client.call_tool(
            "my_storage",
            {"section": "materials", "name_filter": "f" * (gat.MAX_FILTER_CHARS + 1)},
        )


@respx.mock
async def test_my_storage_name_filter_at_limit_passes(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/account/materials").respond(json=[])
    result = await tool_client.call_tool(
        "my_storage",
        {"section": "materials", "name_filter": "f" * gat.MAX_FILTER_CHARS},
    )
    assert result.data["entries"] == []


@respx.mock
async def test_my_unlocks_name_filter_over_limit_raises_before_http(tool_client):
    with pytest.raises(Exception, match="too long"):
        await tool_client.call_tool(
            "my_unlocks",
            {"kind": "skins", "name_filter": "f" * (gat.MAX_FILTER_CHARS + 1)},
        )


@respx.mock
async def test_my_unlocks_name_filter_at_limit_passes(tool_client):
    respx.get(f"{API}/tokeninfo").respond(json=TOKENINFO_ALL)
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/account/dyes").respond(json=[10])
    respx.get(f"{API}/colors", params={"ids": "all"}).respond(
        json=[{"id": 10, "name": "Sky"}]
    )
    result = await tool_client.call_tool(
        "my_unlocks", {"kind": "dyes", "name_filter": "f" * gat.MAX_FILTER_CHARS}
    )
    assert result.data["kind"] == "dyes"
