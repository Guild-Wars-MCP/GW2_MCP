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
