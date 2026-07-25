# WorkOS Auth + Unified Identity Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One person = one account across Discord and remote MCP: WorkOS AuthKit authenticates, Postgres (`persons`/`identities`) is the system of record, the Discord bot gains a link-as-upgrade flow, and the HTTP MCP transport becomes OAuth-required.

**Architecture:** WorkOS AuthKit is authentication only. New `gw2mcp/auth/` package holds pure/stateless building blocks (state tokens, Fernet crypto, WorkOS code exchange, persons repo functions). The admission gate resolves `discord_user_id → (person_id, tier)` inside its existing single aggregate query. Link web routes and a person-gate middleware mount on the existing FastMCP app — no new service.

**Tech Stack:** Python 3.12, fastmcp 3.4.4 (`AuthKitProvider` from `fastmcp.server.auth.providers.workos`), asyncpg, httpx (+respx in tests), `cryptography` (Fernet), discord.py, pydantic-settings, uv.

**Spec:** `docs/superpowers/specs/2026-07-24-workos-auth-design.md` — read it first.

## Global Constraints

- Package manager is **uv**: run tests with `uv run pytest ...`, add deps by editing `pyproject.toml` then `uv sync`.
- **Fail-closed**: any DB/verification error on a gated path denies the request. Never fall back to anonymous on error (spec §Error handling).
- Secrets only in `.env`; never commit `.env`, never log key material or GW2 API keys.
- `run_traces`/gating stays **one aggregate query, no counters tables** for the Discord path.
- Migrations are **written by the implementer but applied by the user** (`supabase migration up`) — never run migrations or start servers yourself (user-runs-mcp-server memory).
- Unit tests never touch Postgres (conftest `settings` fixture uses port 1 = connection refused fast); DB-facing code is tested with `FakePool`-style fakes, real SQL is exercised in the user's smoke test.
- pytest is `asyncio_mode = "auto"` — async tests need no decorator.
- Business logic stays free of discord.py imports; Discord handlers are duck-typed against fake interactions (see `tests/test_discord_bot.py`).
- Existing command name is `/gw2` (not `/ask`); new commands are `/link`, `/unlink`, `/whoami`, `/setkey`.
- Ephemeral replies everywhere on Discord.
- Prompt files are versioned — this plan must NOT touch `agent/prompts.py`.

---

### Task 1: Dependencies, settings, migration

**Files:**
- Modify: `pyproject.toml` (add `cryptography>=43` to `[project] dependencies`)
- Modify: `src/gw2mcp/common/settings.py`
- Create: `supabase/migrations/20260724000000_persons_identities.sql`
- Test: `tests/test_settings_auth.py`

**Interfaces:**
- Consumes: existing `Settings` (pydantic-settings, `.env`-driven).
- Produces: settings fields every later task reads: `workos_client_id`, `workos_api_key`, `authkit_domain`, `public_base_url`, `link_signing_key`, `link_state_ttl_s`, `gw2_key_encryption_key`, `mcp_auth_enabled`, `rate_limit_tier_linked_max`, `rate_limit_tier_trusted_max`, `rate_limit_tier_admin_max`, `mcp_person_rate_max`, `mcp_person_rate_window_s`. Also the DB schema: `persons`, `identities`, `run_traces.person_id`, `mcp_tool_calls`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_settings_auth.py
"""Auth settings surface: safe defaults (auth off, nothing configured)."""

from __future__ import annotations

from gw2mcp.common.settings import Settings


def test_auth_defaults_are_off_and_empty():
    s = Settings(_env_file=None)
    assert s.mcp_auth_enabled is False
    assert s.workos_client_id == ""
    assert s.workos_api_key == ""
    assert s.authkit_domain == ""
    assert s.public_base_url == ""
    assert s.link_signing_key == ""
    assert s.gw2_key_encryption_key == ""
    assert s.link_state_ttl_s == 600.0


def test_tier_limits_defaults():
    s = Settings(_env_file=None)
    # linked > anonymous, and each tier is strictly more permissive
    assert s.rate_limit_user_max < s.rate_limit_tier_linked_max
    assert s.rate_limit_tier_linked_max < s.rate_limit_tier_trusted_max
    assert s.rate_limit_tier_trusted_max < s.rate_limit_tier_admin_max
    assert s.mcp_person_rate_max == 60
    assert s.mcp_person_rate_window_s == 600.0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_settings_auth.py -v`
Expected: FAIL — `AttributeError` / pydantic validation error (fields don't exist).

- [ ] **Step 3: Add settings fields**

In `src/gw2mcp/common/settings.py`, after the Discord adapter block (below `discord_db_pool_size`), insert:

```python
    # WorkOS auth + unified identity (spec docs/superpowers/specs/2026-07-24-workos-auth-design.md)
    # AuthKit authenticates; Postgres (persons/identities) is the system of record.
    workos_client_id: str = ""
    workos_api_key: str = ""  # secret key, used only for the link-flow code exchange
    authkit_domain: str = ""  # e.g. https://your-app.authkit.app
    public_base_url: str = ""  # public HTTPS origin of the HTTP MCP server (also hosts /link/*)
    link_signing_key: str = ""  # HMAC key for /link state tokens
    link_state_ttl_s: float = 600.0
    # Fernet key for GW2 API keys at rest. Generate:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    gw2_key_encryption_key: str = ""
    # OAuth-required HTTP MCP. Fail-closed: enabling without authkit_domain +
    # public_base_url raises at startup rather than serving open.
    mcp_auth_enabled: bool = False
    mcp_person_rate_max: int = 60  # MCP tool calls per person per window
    mcp_person_rate_window_s: float = 600.0
```

And in the rate-limit block (after `rate_limit_guild_window_s`):

```python
    # Per-tier user limits for LINKED persons (share rate_limit_user_window_s;
    # unlinked users keep rate_limit_user_max). Unknown tier falls back to the
    # anonymous max — a typo'd tier must never widen access.
    rate_limit_tier_linked_max: int = 20
    rate_limit_tier_trusted_max: int = 60
    rate_limit_tier_admin_max: int = 1000
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_settings_auth.py -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Add the `cryptography` dependency**

In `pyproject.toml` `[project] dependencies`, add `"cryptography>=43",` (keep the list alphabetical: after `asyncpg`, before `discord.py`). Then run: `uv sync`
Expected: resolves and installs cleanly.

- [ ] **Step 6: Write the migration**

```sql
-- supabase/migrations/20260724000000_persons_identities.sql
-- Unified identity (spec docs/superpowers/specs/2026-07-24-workos-auth-design.md):
-- WorkOS AuthKit authenticates, these tables are the system of record.

create table if not exists persons (
    person_id               uuid primary key default gen_random_uuid(),
    workos_user_id          text not null unique,          -- JWT `sub`
    tier                    text not null default 'linked',
    gw2_api_key_ciphertext  bytea,                         -- Fernet, encrypted app-side
    prefs                   jsonb not null default '{}',
    created_at              timestamptz not null default now()
);

-- One Discord account per person AND one person per Discord account. The
-- (provider, external_id) shape keeps sign-in-with-Discord-via-WorkOS open
-- as a later flow that writes the same row.
create table if not exists identities (
    provider     text not null,
    external_id  text not null,
    person_id    uuid not null references persons (person_id) on delete cascade,
    linked_at    timestamptz not null default now(),
    primary key (provider, external_id),
    unique (provider, person_id)
);

-- Linked users are gated per-person; unlinked/pre-auth rows stay null.
alter table run_traces add column if not exists person_id uuid;
create index if not exists run_traces_person_idx on run_traces (person_id, created_at);

-- Per-person MCP tool-call rate limiting (aggregate-query style, like the
-- Discord gate). Rows older than 7 days are pruned opportunistically.
create table if not exists mcp_tool_calls (
    person_id   uuid not null,
    tool        text not null,
    created_at  timestamptz not null default now()
);
create index if not exists mcp_tool_calls_person_idx on mcp_tool_calls (person_id, created_at);
```

Do NOT apply it — the user runs `supabase migration up` (there are two other unapplied migrations queued: poi_index, run_traces_provider).

- [ ] **Step 7: Run the full suite, then commit**

Run: `uv run pytest`
Expected: all pass.

```bash
git add pyproject.toml uv.lock src/gw2mcp/common/settings.py supabase/migrations/20260724000000_persons_identities.sql tests/test_settings_auth.py
git commit -m "feat: auth settings, cryptography dep, persons/identities migration"
```

---

### Task 2: Link state tokens (`auth/linktoken.py`)

**Files:**
- Create: `src/gw2mcp/auth/__init__.py` (empty)
- Create: `src/gw2mcp/auth/linktoken.py`
- Test: `tests/test_linktoken.py`

**Interfaces:**
- Consumes: stdlib only.
- Produces: `sign_state(key: str, discord_user_id: str, *, now: float, ttl_s: float) -> str` and `verify_state(key: str, token: str, *, now: float) -> str | None` (returns the Discord user id, or None for expired/tampered/malformed). Injectable clock — no `time.time()` inside.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_linktoken.py
"""HMAC state tokens for the /link flow: round-trip, expiry, tamper, garbage."""

from __future__ import annotations

from gw2mcp.auth.linktoken import sign_state, verify_state

KEY = "test-signing-key"


def test_round_trip():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    assert verify_state(KEY, token, now=1500.0) == "123456789"


def test_expired_token_rejected():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    assert verify_state(KEY, token, now=1601.0) is None


def test_wrong_key_rejected():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    assert verify_state("other-key", token, now=1100.0) is None


def test_tampered_payload_rejected():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    payload, sig = token.rsplit(".", 1)
    forged = payload[:-2] + "xx." + sig
    assert verify_state(KEY, forged, now=1100.0) is None


def test_garbage_rejected():
    assert verify_state(KEY, "", now=0.0) is None
    assert verify_state(KEY, "not-a-token", now=0.0) is None
    assert verify_state(KEY, "a.b.c.d", now=0.0) is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_linktoken.py -v`
Expected: FAIL — `ModuleNotFoundError: gw2mcp.auth`.

- [ ] **Step 3: Implement**

Create empty `src/gw2mcp/auth/__init__.py`, then:

```python
# src/gw2mcp/auth/linktoken.py
"""HMAC-signed state tokens for the Discord /link flow.

Format: base64url(json payload).base64url(hmac-sha256). The token rides in
OAuth's own `state` parameter, serving double duty as CSRF protection and the
carrier for the Discord snowflake — no server-side session storage. Clock is
injected (`now`) so expiry is testable.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sig(key: str, payload: str) -> str:
    return _b64e(hmac.new(key.encode(), payload.encode(), hashlib.sha256).digest())


def sign_state(key: str, discord_user_id: str, *, now: float, ttl_s: float) -> str:
    payload = _b64e(json.dumps({"d": discord_user_id, "exp": now + ttl_s}).encode())
    return f"{payload}.{_sig(key, payload)}"


def verify_state(key: str, token: str, *, now: float) -> str | None:
    try:
        payload, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sig(key, payload)):
            return None
        data = json.loads(_b64d(payload))
        if now > float(data["exp"]):
            return None
        return str(data["d"])
    except Exception:
        return None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_linktoken.py -v`
Expected: PASS (5 tests).

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/auth/__init__.py src/gw2mcp/auth/linktoken.py tests/test_linktoken.py
git commit -m "feat: HMAC state tokens for the Discord link flow"
```

---

### Task 3: GW2-key crypto (`auth/crypto.py`)

**Files:**
- Create: `src/gw2mcp/auth/crypto.py`
- Test: `tests/test_auth_crypto.py`

**Interfaces:**
- Consumes: `cryptography.fernet.Fernet`.
- Produces: `encrypt_gw2_key(fernet_key: str, plaintext: str) -> bytes` and `decrypt_gw2_key(fernet_key: str, ciphertext: bytes) -> str | None` — None on any failure (spec: decryption failure = treat as no key stored, log loudly, never crash).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_auth_crypto.py
"""Fernet round-trip for GW2 API keys; decrypt failure -> None, never raises."""

from __future__ import annotations

from cryptography.fernet import Fernet

from gw2mcp.auth.crypto import decrypt_gw2_key, encrypt_gw2_key


def test_round_trip():
    key = Fernet.generate_key().decode()
    ct = encrypt_gw2_key(key, "ABCD-1234-SECRET")
    assert isinstance(ct, bytes)
    assert b"ABCD-1234-SECRET" not in ct
    assert decrypt_gw2_key(key, ct) == "ABCD-1234-SECRET"


def test_wrong_key_returns_none():
    ct = encrypt_gw2_key(Fernet.generate_key().decode(), "secret")
    assert decrypt_gw2_key(Fernet.generate_key().decode(), ct) is None


def test_garbage_ciphertext_returns_none():
    key = Fernet.generate_key().decode()
    assert decrypt_gw2_key(key, b"not-fernet") is None


def test_bad_fernet_key_returns_none():
    assert decrypt_gw2_key("not-a-fernet-key", b"whatever") is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_auth_crypto.py -v`
Expected: FAIL — `ModuleNotFoundError`.

- [ ] **Step 3: Implement**

```python
# src/gw2mcp/auth/crypto.py
"""App-side encryption for stored GW2 API keys (Fernet, key from settings).

A GW2 API key grants read access to account inventory/wallet/characters — it
must never appear in traces, logs, or plaintext at rest. Decrypt failure means
"no key stored": the request continues, the incident is logged loudly.
"""

from __future__ import annotations

import logging

from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)


def encrypt_gw2_key(fernet_key: str, plaintext: str) -> bytes:
    return Fernet(fernet_key.encode()) .encrypt(plaintext.encode())


def decrypt_gw2_key(fernet_key: str, ciphertext: bytes) -> str | None:
    try:
        return Fernet(fernet_key.encode()).decrypt(ciphertext).decode()
    except Exception:
        logger.error("failed to decrypt stored GW2 API key; treating as absent")
        return None
```

(Fix the stray space in `encrypt_gw2_key` when typing it — shown here to remind you ruff will catch formatting: run `uv run ruff check src tests` before committing.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_auth_crypto.py -v && uv run ruff check src/gw2mcp/auth`
Expected: PASS, no lint errors.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/auth/crypto.py tests/test_auth_crypto.py
git commit -m "feat: Fernet encryption helpers for stored GW2 API keys"
```

---

### Task 4: WorkOS authorize-URL + code exchange (`auth/workos_link.py`)

**Files:**
- Create: `src/gw2mcp/auth/workos_link.py`
- Test: `tests/test_workos_link.py`

**Interfaces:**
- Consumes: `Settings` fields `workos_client_id`, `workos_api_key`, `public_base_url`; an injected `httpx.AsyncClient`.
- Produces:
  - `@dataclass(frozen=True) WorkOSUser: id: str; email: str | None`
  - `authorize_url(settings: Settings, state: str) -> str` (pure)
  - `async exchange_code(http: httpx.AsyncClient, settings: Settings, code: str) -> WorkOSUser`, raises `ExchangeError` on any non-200/malformed response.
- WorkOS endpoints (raw httpx, no SDK — repo already contract-tests HTTP with respx): authorize is `GET https://api.workos.com/user_management/authorize`, exchange is `POST https://api.workos.com/user_management/authenticate` with JSON `{client_id, client_secret, grant_type: "authorization_code", code}`; response JSON has `user.id`, `user.email`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_workos_link.py
"""WorkOS link-flow HTTP contract: authorize URL shape, code exchange, errors."""

from __future__ import annotations

import httpx
import pytest
import respx

from gw2mcp.auth.workos_link import ExchangeError, WorkOSUser, authorize_url, exchange_code

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}, "access_token": "tok"}


def _settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test_456"
    settings.public_base_url = "https://gw2.example.com"
    return settings


def test_authorize_url_contains_required_params(settings):
    url = authorize_url(_settings(settings), "STATE_TOKEN")
    assert url.startswith("https://api.workos.com/user_management/authorize?")
    assert "client_id=client_123" in url
    assert "response_type=code" in url
    assert "provider=authkit" in url
    assert "state=STATE_TOKEN" in url
    assert "redirect_uri=https%3A%2F%2Fgw2.example.com%2Flink%2Fcallback" in url


@respx.mock
async def test_exchange_code_success(settings):
    route = respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    async with httpx.AsyncClient() as http:
        user = await exchange_code(http, _settings(settings), "CODE123")
    assert user == WorkOSUser(id="user_01ABC", email="p@example.com")
    body = route.calls[0].request.content
    assert b'"grant_type": "authorization_code"' in body or b'"grant_type":"authorization_code"' in body


@respx.mock
async def test_exchange_non_200_raises(settings):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(ExchangeError):
            await exchange_code(http, _settings(settings), "BAD")


@respx.mock
async def test_exchange_malformed_body_raises(settings):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json={"unexpected": True})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(ExchangeError):
            await exchange_code(http, _settings(settings), "CODE")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_workos_link.py -v`
Expected: FAIL — `ModuleNotFoundError`.

- [ ] **Step 3: Implement**

```python
# src/gw2mcp/auth/workos_link.py
"""WorkOS User Management HTTP calls for the Discord link flow.

Raw httpx (no workos SDK): one GET-URL builder and one POST, contract-tested
with respx like the LLM providers. The api key is only ever used here.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from gw2mcp.common.settings import Settings

WORKOS_API = "https://api.workos.com"


class ExchangeError(Exception):
    """Code exchange failed (non-200, network error, malformed body)."""


@dataclass(frozen=True)
class WorkOSUser:
    id: str
    email: str | None


def redirect_uri(settings: Settings) -> str:
    return f"{settings.public_base_url.rstrip('/')}/link/callback"


def authorize_url(settings: Settings, state: str) -> str:
    query = urlencode(
        {
            "client_id": settings.workos_client_id,
            "redirect_uri": redirect_uri(settings),
            "response_type": "code",
            "provider": "authkit",
            "state": state,
        }
    )
    return f"{WORKOS_API}/user_management/authorize?{query}"


async def exchange_code(http: httpx.AsyncClient, settings: Settings, code: str) -> WorkOSUser:
    try:
        response = await http.post(
            f"{WORKOS_API}/user_management/authenticate",
            json={
                "client_id": settings.workos_client_id,
                "client_secret": settings.workos_api_key,
                "grant_type": "authorization_code",
                "code": code,
            },
        )
    except httpx.HTTPError as exc:
        raise ExchangeError(f"workos authenticate request failed: {exc}") from exc
    if response.status_code != 200:
        raise ExchangeError(f"workos authenticate returned {response.status_code}")
    try:
        user = response.json()["user"]
        return WorkOSUser(id=user["id"], email=user.get("email"))
    except Exception as exc:
        raise ExchangeError("workos authenticate response missing user") from exc
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_workos_link.py -v`
Expected: PASS (4 tests).

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/auth/workos_link.py tests/test_workos_link.py
git commit -m "feat: WorkOS authorize URL + code exchange (respx-contract-tested)"
```

---

### Task 5: Persons repo (`auth/persons.py`)

**Files:**
- Create: `src/gw2mcp/auth/persons.py`
- Test: `tests/test_persons.py`

**Interfaces:**
- Consumes: an asyncpg-shaped pool (`fetchrow`, `execute`, `acquire`); `identities`/`persons` schema from Task 1.
- Produces (module-level async functions, stateless like `AdmissionGate`):
  - `@dataclass(frozen=True) PersonRow: person_id: str; tier: str`
  - `class LinkOutcome(Enum): LINKED; ALREADY_LINKED; PERSON_HAS_OTHER_DISCORD`
  - `async get_or_create_by_workos_id(pool, workos_user_id: str) -> PersonRow`
  - `async resolve_discord(pool, discord_user_id: str) -> PersonRow | None`
  - `async link_discord(pool, discord_user_id: str, workos_user_id: str) -> LinkOutcome` (single transaction)
  - `async unlink_discord(pool, discord_user_id: str) -> bool` (True if a row was deleted)
  - `async set_gw2_key(pool, person_id: str, ciphertext: bytes | None) -> None`
  - `async has_gw2_key(pool, person_id: str) -> bool`

- [ ] **Step 1: Write the failing tests**

Unit tests script an asyncpg-shaped fake (transactions included) and assert SQL params + outcome mapping. Real SQL is exercised in the Task 11 smoke test.

```python
# tests/test_persons.py
"""Persons repo: get-or-create, resolve, link transaction outcomes, key storage."""

from __future__ import annotations

import contextlib
import uuid

import asyncpg

from gw2mcp.auth.persons import (
    LinkOutcome,
    PersonRow,
    get_or_create_by_workos_id,
    has_gw2_key,
    link_discord,
    resolve_discord,
    set_gw2_key,
    unlink_discord,
)

PID = uuid.uuid4()


class FakeConn:
    """Scripted fetchrow results, recorded execute calls, unique-violation on cue."""

    def __init__(self, rows: list, raise_unique_on_insert: bool = False):
        self.rows = list(rows)
        self.raise_unique = raise_unique_on_insert
        self.executed: list[tuple] = []

    async def fetchrow(self, query, *args):
        self.executed.append((query, args))
        return self.rows.pop(0)

    async def execute(self, query, *args):
        self.executed.append((query, args))
        if self.raise_unique and "insert into identities" in query:
            raise asyncpg.UniqueViolationError("duplicate")
        return "DELETE 1"

    def transaction(self):
        return contextlib.nullcontext()


class FakePool(FakeConn):
    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self


async def test_get_or_create_returns_person_row():
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}])
    row = await get_or_create_by_workos_id(pool, "user_01ABC")
    assert row == PersonRow(person_id=str(PID), tier="linked")
    assert pool.executed[0][1] == ("user_01ABC",)


async def test_resolve_discord_hit_and_miss():
    pool = FakePool(rows=[{"person_id": PID, "tier": "trusted"}])
    assert await resolve_discord(pool, "555") == PersonRow(person_id=str(PID), tier="trusted")
    pool = FakePool(rows=[None])
    assert await resolve_discord(pool, "555") is None


async def test_link_discord_fresh_link():
    # script: upsert person -> row, existing identity check -> None, insert -> ok
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}, None])
    assert await link_discord(pool, "555", "user_01ABC") is LinkOutcome.LINKED


async def test_link_discord_already_linked():
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}, {"person_id": PID}])
    assert await link_discord(pool, "555", "user_01ABC") is LinkOutcome.ALREADY_LINKED


async def test_link_discord_person_has_other_discord():
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}, None], raise_unique_on_insert=True)
    assert await link_discord(pool, "555", "user_01ABC") is LinkOutcome.PERSON_HAS_OTHER_DISCORD


async def test_unlink_true_then_false():
    pool = FakePool(rows=[])
    assert await unlink_discord(pool, "555") is True  # "DELETE 1"

    class NoRowPool(FakePool):
        async def execute(self, query, *args):
            return "DELETE 0"

    assert await unlink_discord(NoRowPool(rows=[]), "555") is False


async def test_set_and_has_gw2_key():
    pool = FakePool(rows=[{"has_key": True}])
    await set_gw2_key(pool, str(PID), b"ciphertext")
    assert any(b"ciphertext" in args for _, args in pool.executed if args)
    assert await has_gw2_key(pool, str(PID)) is True
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_persons.py -v`
Expected: FAIL — `ModuleNotFoundError`.

- [ ] **Step 3: Implement**

```python
# src/gw2mcp/auth/persons.py
"""System-of-record queries for unified identity (persons + identities).

Stateless module functions taking the pool per call, like AdmissionGate.
link_discord runs in one transaction — the spec's "no partial writes" rule.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import Enum

import asyncpg


@dataclass(frozen=True)
class PersonRow:
    person_id: str
    tier: str


class LinkOutcome(Enum):
    LINKED = "linked"
    ALREADY_LINKED = "already_linked"
    PERSON_HAS_OTHER_DISCORD = "person_has_other_discord"


_UPSERT_PERSON = """
insert into persons (workos_user_id) values ($1)
on conflict (workos_user_id) do update set workos_user_id = excluded.workos_user_id
returning person_id, tier
"""

_RESOLVE_DISCORD = """
select p.person_id, p.tier from identities i
join persons p using (person_id)
where i.provider = 'discord' and i.external_id = $1
"""


async def get_or_create_by_workos_id(pool, workos_user_id: str) -> PersonRow:
    row = await pool.fetchrow(_UPSERT_PERSON, workos_user_id)
    return PersonRow(person_id=str(row["person_id"]), tier=row["tier"])


async def resolve_discord(pool, discord_user_id: str) -> PersonRow | None:
    row = await pool.fetchrow(_RESOLVE_DISCORD, discord_user_id)
    if row is None:
        return None
    return PersonRow(person_id=str(row["person_id"]), tier=row["tier"])


async def link_discord(pool, discord_user_id: str, workos_user_id: str) -> LinkOutcome:
    async with pool.acquire() as conn:
        async with conn.transaction():
            person = await conn.fetchrow(_UPSERT_PERSON, workos_user_id)
            existing = await conn.fetchrow(
                "select person_id from identities where provider = 'discord' and external_id = $1",
                discord_user_id,
            )
            if existing is not None:
                return LinkOutcome.ALREADY_LINKED
            try:
                await conn.execute(
                    "insert into identities (provider, external_id, person_id)"
                    " values ('discord', $1, $2)",
                    discord_user_id,
                    person["person_id"],
                )
            except asyncpg.UniqueViolationError:
                # (provider, person_id) unique: this person already has a
                # different Discord account linked.
                return LinkOutcome.PERSON_HAS_OTHER_DISCORD
            return LinkOutcome.LINKED


async def unlink_discord(pool, discord_user_id: str) -> bool:
    status = await pool.execute(
        "delete from identities where provider = 'discord' and external_id = $1",
        discord_user_id,
    )
    return status == "DELETE 1"


async def set_gw2_key(pool, person_id: str, ciphertext: bytes | None) -> None:
    await pool.execute(
        "update persons set gw2_api_key_ciphertext = $2 where person_id = $1",
        uuid.UUID(person_id),
        ciphertext,
    )


async def has_gw2_key(pool, person_id: str) -> bool:
    row = await pool.fetchrow(
        "select gw2_api_key_ciphertext is not null as has_key from persons where person_id = $1",
        uuid.UUID(person_id),
    )
    return bool(row and row["has_key"])
```

Note: the transaction-inside-`PERSON_HAS_OTHER_DISCORD` path returns from inside `conn.transaction()` after a failed insert — asyncpg would normally poison the transaction. To keep the early return clean, wrap the identity insert in a savepoint: replace the `try/except` body with

```python
            try:
                async with conn.transaction():  # savepoint — rolls back just the insert
                    await conn.execute(
                        "insert into identities (provider, external_id, person_id)"
                        " values ('discord', $1, $2)",
                        discord_user_id,
                        person["person_id"],
                    )
            except asyncpg.UniqueViolationError:
                return LinkOutcome.PERSON_HAS_OTHER_DISCORD
```

(The fake's `transaction()` returning `nullcontext()` covers both nesting levels.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_persons.py -v`
Expected: PASS (7 tests).

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/auth/persons.py tests/test_persons.py
git commit -m "feat: persons repo — get-or-create, discord link transaction, gw2 key storage"
```

---

### Task 6: Gate learns persons and tiers (`agent/gating.py`)

**Files:**
- Modify: `src/gw2mcp/agent/gating.py`
- Test: `tests/test_gating.py` (extend — keep every existing test passing, updated for the new return type)

**Interfaces:**
- Consumes: settings tier fields from Task 1; `identities`/`persons` schema.
- Produces:
  - `@dataclass(frozen=True) GateResult: verdict: Verdict; person_id: str | None = None; tier: str | None = None`
  - `AdmissionGate.check(pool, user_id, guild_id) -> GateResult` (was `-> Verdict`)
  - `tier_user_max(settings: Settings, tier: str) -> int` — unknown tier falls back to `rate_limit_user_max` (never widens).
- **Breaking change:** Task 7 updates the Discord adapter call site in the same PR-sized arc; until then `tests/test_discord_bot.py` will fail — that is expected ONLY between Tasks 6 and 7. Run the full suite at the end of Task 7, not Task 6.

- [ ] **Step 1: Update + extend the tests**

In `tests/test_gating.py`: extend `FakePool.__init__` row to include the two new columns, and update assertions from `is Verdict.X` to `.verdict is Verdict.X`:

```python
class FakePool:
    def __init__(
        self,
        month_spend=0,
        user_count=0,
        guild_count=0,
        person_id=None,
        tier=None,
        person_count=0,
        raises=False,
    ):
        self._row = {
            "month_spend": month_spend,
            "user_count": user_count,
            "guild_count": guild_count,
            "person_id": person_id,
            "tier": tier,
            "person_count": person_count,
        }
        self._raises = raises
        self.queries: list[tuple] = []

    async def fetchrow(self, query, *args):
        self.queries.append(args)
        if self._raises:
            raise ConnectionError("db down")
        return self._row
```

Mechanical updates to the existing six tests (example: `assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.ALLOW`). Then add:

```python
import uuid

PID = uuid.uuid4()


async def test_linked_user_gets_tier_limit_not_anonymous_limit(settings):
    gate = AdmissionGate(settings)
    # over the anonymous cap (5) but under the linked cap (20) — allowed
    pool = FakePool(person_id=PID, tier="linked", person_count=settings.rate_limit_user_max)
    result = await gate.check(pool, "u1", "g1")
    assert result.verdict is Verdict.ALLOW
    assert result.person_id == str(PID)
    assert result.tier == "linked"


async def test_linked_user_over_tier_limit(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(person_id=PID, tier="linked", person_count=settings.rate_limit_tier_linked_max)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_unknown_tier_falls_back_to_anonymous_max(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(person_id=PID, tier="mystery", person_count=settings.rate_limit_user_max)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_unlinked_user_keeps_anonymous_behavior(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(user_count=settings.rate_limit_user_max)
    result = await gate.check(pool, "u1", "g1")
    assert result.verdict is Verdict.USER_RATE_LIMITED
    assert result.person_id is None


async def test_budget_exceeded_still_wins_for_linked_users(settings):
    from decimal import Decimal

    gate = AdmissionGate(settings)
    pool = FakePool(
        month_spend=Decimal(str(settings.monthly_budget_usd)), person_id=PID, tier="admin"
    )
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.BUDGET_EXCEEDED
```

- [ ] **Step 2: Run tests to verify the new ones fail**

Run: `uv run pytest tests/test_gating.py -v`
Expected: FAIL — `GateResult` doesn't exist / `.verdict` attribute errors.

- [ ] **Step 3: Implement**

Replace `_GATE_SQL` and `check` in `src/gw2mcp/agent/gating.py`; add `GateResult` and `tier_user_max`. Keep the module docstring's fail-closed paragraph, appending: "Identity resolution (discord id → person/tier) rides in the same query; linked persons are limited per-person by tier, unlinked users by the anonymous limits."

```python
from dataclasses import dataclass


@dataclass(frozen=True)
class GateResult:
    verdict: Verdict
    person_id: str | None = None
    tier: str | None = None


def tier_user_max(settings: Settings, tier: str) -> int:
    # Unknown tier must never widen access — fall back to the anonymous max.
    return {
        "linked": settings.rate_limit_tier_linked_max,
        "trusted": settings.rate_limit_tier_trusted_max,
        "admin": settings.rate_limit_tier_admin_max,
    }.get(tier, settings.rate_limit_user_max)


_GATE_SQL = """
with person as (
  select p.person_id, p.tier
  from identities i join persons p using (person_id)
  where i.provider = 'discord' and i.external_id = $1
)
select
  (select person_id from person) as person_id,
  (select tier from person) as tier,
  (select coalesce(sum(cost_usd), 0) from run_traces
    where created_at >= date_trunc('month', now())) as month_spend,
  (select count(*) from run_traces
    where user_id = $1 and created_at >= now() - make_interval(secs => $2)) as user_count,
  (select count(*) from run_traces
    where person_id = (select person_id from person)
      and created_at >= now() - make_interval(secs => $2)) as person_count,
  (select count(*) from run_traces
    where guild_id = $3 and created_at >= now() - make_interval(secs => $4)) as guild_count
"""


class AdmissionGate:
    """Stateless — every check is a fresh query; nothing to reset or warm."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def check(self, pool: Pool | None, user_id: str, guild_id: str | None) -> GateResult:
        if pool is None:
            return GateResult(Verdict.UNAVAILABLE)
        s = self._settings
        try:
            row = await pool.fetchrow(
                _GATE_SQL,
                user_id,
                float(s.rate_limit_user_window_s),
                guild_id,
                float(s.rate_limit_guild_window_s),
            )
        except Exception:
            logger.exception("admission gate query failed; failing closed")
            return GateResult(Verdict.UNAVAILABLE)
        person_id = str(row["person_id"]) if row["person_id"] is not None else None
        tier = row["tier"]

        def result(verdict: Verdict) -> GateResult:
            return GateResult(verdict, person_id=person_id, tier=tier)

        # cost_usd is numeric -> Decimal; compare as float explicitly.
        if float(row["month_spend"] or 0) >= s.monthly_budget_usd:
            return result(Verdict.BUDGET_EXCEEDED)
        if person_id is not None:
            if row["person_count"] >= tier_user_max(s, tier):
                return result(Verdict.USER_RATE_LIMITED)
        elif row["user_count"] >= s.rate_limit_user_max:
            return result(Verdict.USER_RATE_LIMITED)
        if guild_id is not None and row["guild_count"] >= s.rate_limit_guild_max:
            return result(Verdict.GUILD_RATE_LIMITED)
        return result(Verdict.ALLOW)
```

- [ ] **Step 4: Run gating tests to verify they pass**

Run: `uv run pytest tests/test_gating.py -v`
Expected: PASS (11 tests). `tests/test_discord_bot.py` now FAILS — expected; Task 7 fixes the call site. Do NOT run the full suite yet.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/agent/gating.py tests/test_gating.py
git commit -m "feat: admission gate resolves person/tier, per-tier limits (GateResult)"
```

---

### Task 7: Thread person_id through traces and the Discord call site

**Files:**
- Modify: `src/gw2mcp/agent/types.py` (`UserContext`, `RunTrace`)
- Modify: `src/gw2mcp/agent/core.py` (the `RunTrace(...)` construction, ~line 92)
- Modify: `src/gw2mcp/agent/tracelog.py` (`persist_run_trace` insert)
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py` (`handle_ask` uses `GateResult`)
- Test: `tests/test_discord_bot.py` (fix fakes), `tests/test_agent_core.py` (only if it constructs UserContext positionally — fields are keyword-defaulted, so likely untouched)

**Interfaces:**
- Consumes: `GateResult` from Task 6.
- Produces: `UserContext(user_id, guild_id, person_id: str | None = None)`; `RunTrace.person_id: str | None = None`; `run_traces` insert writes `person_id` as `$16` (uuid or None). Discord's `handle_ask` passes `result.person_id` into `UserContext`.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_discord_bot.py` (follow its existing fake-gate pattern — the file has a fake gate/pool/agent; update the fake gate to return `GateResult` and fix any `Verdict` return values it had, then add):

```python
from gw2mcp.agent.gating import GateResult, Verdict


async def test_person_id_flows_from_gate_to_user_context(...):  # use the file's existing fixture style
    # fake gate returns GateResult(Verdict.ALLOW, person_id="pid-1", tier="linked")
    # fake agent records the UserContext it was called with
    # assert recorded_user_context.person_id == "pid-1"
```

Write it concretely against the file's actual fixtures (read the file first — it already fakes `interaction`, gate, and agent; mirror an existing ALLOW-path test and assert on the captured `UserContext`).

Add to `tests/test_agent_core.py`-adjacent or a new small test in the same file for tracelog params:

```python
# in tests/test_discord_bot.py or tests/test_agent_core.py — wherever RunTrace fits the file's style
import uuid as uuid_mod

from gw2mcp.agent import tracelog
from gw2mcp.agent.types import RunTrace


class RecordingPool:
    def __init__(self):
        self.args = None

    async def execute(self, query, *args):
        self.args = (query, args)


async def test_persist_run_trace_writes_person_id():
    pool = RecordingPool()
    trace = RunTrace(question="q", model_id="m", person_id=str(uuid_mod.uuid4()))
    await tracelog.persist_run_trace(pool, trace)
    query, args = pool.args
    assert "person_id" in query
    assert args[-1] == uuid_mod.UUID(trace.person_id)


async def test_persist_run_trace_null_person_id():
    pool = RecordingPool()
    await tracelog.persist_run_trace(pool, RunTrace(question="q", model_id="m"))
    _, args = pool.args
    assert args[-1] is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_discord_bot.py -v`
Expected: FAIL — `person_id` unknown field / fakes return old type.

- [ ] **Step 3: Implement**

`types.py`: add `person_id: str | None = None` to BOTH `UserContext` (after `guild_id`) and `RunTrace` (after `guild_id`). Update `UserContext`'s docstring: person_id is the unified-identity id resolved by the admission gate; like user ids it never enters LLM context.

`core.py` (~line 92): add `person_id=user.person_id,` to the `RunTrace(...)` construction alongside `user_id`/`guild_id`.

`tracelog.py` `persist_run_trace`: extend the insert to 16 columns/params:

```python
            "insert into run_traces (run_id, question, model_id, provider, rounds_used,"
            " tool_call_count, input_tokens, output_tokens, cost_usd, latency_ms,"
            " timed_out, hit_round_cap, error, user_id, guild_id, person_id)"
            " values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)",
```

with final argument:

```python
            uuid.UUID(trace.person_id) if trace.person_id else None,
```

`discord_bot.py` `handle_ask`: the gate call becomes

```python
            result = await deps.gate.check(await deps.pool.get(), user_id, guild_id)
            if result.verdict is not Verdict.ALLOW:
                await interaction.edit_original_response(
                    content=gate_message(result.verdict, deps.settings)
                )
                return
            answer = await deps.agent.ask(
                question,
                UserContext(user_id=user_id, guild_id=guild_id, person_id=result.person_id),
                on_progress=progress,
            )
```

- [ ] **Step 4: Run the FULL suite**

Run: `uv run pytest`
Expected: everything passes, including the tests broken at Task 6.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/agent/types.py src/gw2mcp/agent/core.py src/gw2mcp/agent/tracelog.py src/gw2mcp/agent/adapters/discord_bot.py tests/test_discord_bot.py tests/test_agent_core.py
git commit -m "feat: person_id threads gate -> UserContext -> RunTrace -> run_traces"
```

---

### Task 8: Discord commands — /link, /unlink, /whoami, /setkey

**Files:**
- Modify: `src/gw2mcp/agent/adapters/discord_render.py` (copy/render helpers — pure, no discord.py)
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py` (handlers + command registration + `/setkey` modal)
- Test: `tests/test_discord_render.py`, `tests/test_discord_bot.py`

**Interfaces:**
- Consumes: `sign_state` (Task 2), `encrypt_gw2_key` (Task 3), persons functions (Task 5), settings (Task 1).
- Produces, in `discord_render.py`:
  - `def link_message(url: str) -> str`
  - `LINK_NOT_CONFIGURED: str`, `LINK_UNAVAILABLE: str`, `ALREADY_LINKED_TEXT: str`
  - `def whoami_message(tier: str, has_key: bool) -> str`, `WHOAMI_UNLINKED: str`
  - `UNLINK_DONE: str`, `UNLINK_NOT_LINKED: str`
  - `SETKEY_SAVED: str`, `SETKEY_CLEARED: str`, `SETKEY_NOT_LINKED: str`
- Produces, in `discord_bot.py` (duck-typed, testable): `async handle_link(interaction, deps)`, `async handle_unlink(interaction, deps)`, `async handle_whoami(interaction, deps)`, `async handle_setkey_submit(interaction, key_text: str, deps)`.
- Helper: `def link_configured(settings) -> bool` — true iff `public_base_url and link_signing_key and workos_client_id and workos_api_key` (lives in `discord_bot.py`; the MCP side re-implements the same check in Task 9's `app.py` — keep the two in sync).

- [ ] **Step 1: Write failing render tests**

Append to `tests/test_discord_render.py` (match its existing style):

```python
from gw2mcp.agent.adapters.discord_render import (
    ALREADY_LINKED_TEXT,
    LINK_NOT_CONFIGURED,
    LINK_UNAVAILABLE,
    SETKEY_CLEARED,
    SETKEY_NOT_LINKED,
    SETKEY_SAVED,
    UNLINK_DONE,
    UNLINK_NOT_LINKED,
    WHOAMI_UNLINKED,
    link_message,
    whoami_message,
)


def test_link_message_contains_url_and_expiry_hint():
    msg = link_message("https://gw2.example.com/link/start?state=abc")
    assert "https://gw2.example.com/link/start?state=abc" in msg
    assert "10 minutes" in msg


def test_whoami_message_variants():
    linked = whoami_message("trusted", has_key=True)
    assert "trusted" in linked
    assert "stored" in linked
    no_key = whoami_message("linked", has_key=False)
    assert "no GW2 API key" in no_key


def test_static_copy_is_nonempty_and_distinct():
    texts = {
        ALREADY_LINKED_TEXT,
        LINK_NOT_CONFIGURED,
        LINK_UNAVAILABLE,
        SETKEY_CLEARED,
        SETKEY_NOT_LINKED,
        SETKEY_SAVED,
        UNLINK_DONE,
        UNLINK_NOT_LINKED,
        WHOAMI_UNLINKED,
    }
    assert len(texts) == 9
    assert all(t.strip() for t in texts)
```

- [ ] **Step 2: Run to verify failure, then implement render copy**

Run: `uv run pytest tests/test_discord_render.py -v` → ImportError.

Append to `discord_render.py`:

```python
# --- account linking copy (auth spec 2026-07-24) ---

LINK_NOT_CONFIGURED = (
    "Account linking isn't configured on this bot yet. Ask the bot owner to set "
    "the WorkOS settings."
)
LINK_UNAVAILABLE = "Account linking is temporarily unavailable — please try again in a bit."
ALREADY_LINKED_TEXT = (
    "This Discord account is already linked. Use /unlink first if you want to re-link."
)
WHOAMI_UNLINKED = (
    "You're not linked yet — you're on the anonymous tier. Use /link to connect your "
    "account for higher limits."
)
UNLINK_DONE = "Unlinked. Your account and history remain; use /link any time to re-link."
UNLINK_NOT_LINKED = "Nothing to unlink — this Discord account isn't linked."
SETKEY_NOT_LINKED = "You need to /link your account before storing a GW2 API key."
SETKEY_SAVED = "GW2 API key saved (encrypted). Use /setkey with an empty value to remove it."
SETKEY_CLEARED = "Stored GW2 API key removed."


def link_message(url: str) -> str:
    return (
        "Link your account: open this URL (valid for 10 minutes, only you can see "
        f"this message):\n{url}"
    )


def whoami_message(tier: str, has_key: bool) -> str:
    key_line = "GW2 API key: stored (encrypted)" if has_key else "no GW2 API key stored"
    return f"Linked ✅ — tier: **{tier}**. {key_line}."
```

Run: `uv run pytest tests/test_discord_render.py -v` → PASS.

- [ ] **Step 3: Write failing handler tests**

Append to `tests/test_discord_bot.py`, reusing the file's existing fake-interaction pattern (it has a fake with `.response.send_message` / `.user.id`; extend as needed). Monkeypatch the persons functions where they're *used* (`gw2mcp.agent.adapters.discord_bot`), not where defined:

```python
from gw2mcp.agent.adapters import discord_bot
from gw2mcp.auth.persons import LinkOutcome, PersonRow


async def test_link_unconfigured(deps_fixture, fake_interaction):  # adapt names to file's fixtures
    # deps.settings has empty workos fields by default
    await discord_bot.handle_link(fake_interaction, deps)
    assert "isn't configured" in fake_interaction.sent_messages[-1]


async def test_link_produces_signed_url(deps, fake_interaction, monkeypatch):
    deps.settings.workos_client_id = "c"
    deps.settings.workos_api_key = "k"
    deps.settings.public_base_url = "https://gw2.example.com"
    deps.settings.link_signing_key = "sk"

    async def no_person(pool, discord_user_id):
        return None

    monkeypatch.setattr(discord_bot.persons, "resolve_discord", no_person)
    await discord_bot.handle_link(fake_interaction, deps)
    msg = fake_interaction.sent_messages[-1]
    assert "https://gw2.example.com/link/start?state=" in msg


async def test_link_already_linked(deps, fake_interaction, monkeypatch):
    # configure settings as above; resolve_discord returns PersonRow -> ALREADY_LINKED_TEXT
    ...


async def test_whoami_linked_and_unlinked(...):
    # resolve_discord -> PersonRow("pid", "linked"), has_gw2_key -> False => whoami_message text
    # resolve_discord -> None => WHOAMI_UNLINKED
    ...


async def test_setkey_encrypts_and_stores(deps, fake_interaction, monkeypatch):
    from cryptography.fernet import Fernet

    deps.settings.gw2_key_encryption_key = Fernet.generate_key().decode()
    stored = {}

    async def fake_set(pool, person_id, ciphertext):
        stored["ct"] = ciphertext

    async def linked(pool, discord_user_id):
        return PersonRow(person_id="00000000-0000-0000-0000-000000000001", tier="linked")

    monkeypatch.setattr(discord_bot.persons, "resolve_discord", linked)
    monkeypatch.setattr(discord_bot.persons, "set_gw2_key", fake_set)
    await discord_bot.handle_setkey_submit(fake_interaction, "MY-GW2-KEY", deps)
    assert stored["ct"] is not None
    assert b"MY-GW2-KEY" not in stored["ct"]  # never stored plaintext
```

Flesh out the `...` bodies concretely against the file's real fixture names once read — the assertions above are the required behavior.

- [ ] **Step 4: Implement handlers + wiring**

In `discord_bot.py`, add imports:

```python
import time

from gw2mcp.agent.adapters.discord_render import (
    ALREADY_LINKED_TEXT,
    LINK_NOT_CONFIGURED,
    LINK_UNAVAILABLE,
    SETKEY_CLEARED,
    SETKEY_NOT_LINKED,
    SETKEY_SAVED,
    UNLINK_DONE,
    UNLINK_NOT_LINKED,
    WHOAMI_UNLINKED,
    link_message,
    whoami_message,
)
from gw2mcp.auth import persons
from gw2mcp.auth.crypto import encrypt_gw2_key
from gw2mcp.auth.linktoken import sign_state
from gw2mcp.common.settings import Settings
```

Handlers (module level, duck-typed like `handle_ask`):

```python
def link_configured(settings: Settings) -> bool:
    return bool(
        settings.public_base_url
        and settings.link_signing_key
        and settings.workos_client_id
        and settings.workos_api_key
    )


async def handle_link(interaction, deps: BotDeps) -> None:
    if not link_configured(deps.settings):
        await interaction.response.send_message(LINK_NOT_CONFIGURED, ephemeral=True)
        return
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    user_id = str(interaction.user.id)
    if await persons.resolve_discord(pool, user_id) is not None:
        await interaction.response.send_message(ALREADY_LINKED_TEXT, ephemeral=True)
        return
    s = deps.settings
    state = sign_state(s.link_signing_key, user_id, now=time.time(), ttl_s=s.link_state_ttl_s)
    url = f"{s.public_base_url.rstrip('/')}/link/start?state={state}"
    await interaction.response.send_message(link_message(url), ephemeral=True)


async def handle_unlink(interaction, deps: BotDeps) -> None:
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    removed = await persons.unlink_discord(pool, str(interaction.user.id))
    await interaction.response.send_message(
        UNLINK_DONE if removed else UNLINK_NOT_LINKED, ephemeral=True
    )


async def handle_whoami(interaction, deps: BotDeps) -> None:
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    person = await persons.resolve_discord(pool, str(interaction.user.id))
    if person is None:
        await interaction.response.send_message(WHOAMI_UNLINKED, ephemeral=True)
        return
    has_key = await persons.has_gw2_key(pool, person.person_id)
    await interaction.response.send_message(whoami_message(person.tier, has_key), ephemeral=True)


async def handle_setkey_submit(interaction, key_text: str, deps: BotDeps) -> None:
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    person = await persons.resolve_discord(pool, str(interaction.user.id))
    if person is None:
        await interaction.response.send_message(SETKEY_NOT_LINKED, ephemeral=True)
        return
    key_text = key_text.strip()
    if not key_text:
        await persons.set_gw2_key(pool, person.person_id, None)
        await interaction.response.send_message(SETKEY_CLEARED, ephemeral=True)
        return
    ciphertext = encrypt_gw2_key(deps.settings.gw2_key_encryption_key, key_text)
    await persons.set_gw2_key(pool, person.person_id, ciphertext)
    await interaction.response.send_message(SETKEY_SAVED, ephemeral=True)
```

Wiring in `GW2Bot._register_commands` (discord.py-only, not unit-tested — matches the existing pattern where handlers carry the logic):

```python
        @self.tree.command(name="link", description="Link your account for higher limits")
        async def link(interaction: discord.Interaction) -> None:
            await handle_link(interaction, self._deps)

        @self.tree.command(name="unlink", description="Unlink your account")
        async def unlink(interaction: discord.Interaction) -> None:
            await handle_unlink(interaction, self._deps)

        @self.tree.command(name="whoami", description="Show link status and tier")
        async def whoami(interaction: discord.Interaction) -> None:
            await handle_whoami(interaction, self._deps)

        @self.tree.command(name="setkey", description="Store your GW2 API key (encrypted)")
        async def setkey(interaction: discord.Interaction) -> None:
            deps = self._deps
            if not deps.settings.gw2_key_encryption_key:
                await interaction.response.send_message(LINK_NOT_CONFIGURED, ephemeral=True)
                return

            class SetKeyModal(discord.ui.Modal, title="Store GW2 API key"):
                key = discord.ui.TextInput(
                    label="GW2 API key (leave empty to clear)",
                    required=False,
                    style=discord.TextStyle.short,
                )

                async def on_submit(modal_self, modal_interaction: discord.Interaction) -> None:
                    await handle_setkey_submit(modal_interaction, str(modal_self.key.value), deps)

            await interaction.response.send_modal(SetKeyModal())
```

- [ ] **Step 5: Run the full suite, ruff, commit**

Run: `uv run pytest && uv run ruff check src tests`
Expected: all pass.

```bash
git add src/gw2mcp/agent/adapters/discord_render.py src/gw2mcp/agent/adapters/discord_bot.py tests/test_discord_render.py tests/test_discord_bot.py
git commit -m "feat: /link /unlink /whoami /setkey Discord commands"
```

---

### Task 9: Link web routes on the FastMCP app

**Files:**
- Create: `src/gw2mcp/mcpserver/link_routes.py`
- Modify: `src/gw2mcp/mcpserver/app.py` (register routes when link is configured)
- Test: `tests/test_link_routes.py`

**Interfaces:**
- Consumes: `verify_state` (Task 2), `authorize_url`/`exchange_code` (Task 4), `persons.link_discord` (Task 5), `ServerDeps` (has `settings`, `pool`, `http`), `DepsHolder` (use the same accessor the tool modules use — check `gw2api_tools.py` for the exact method name before writing code).
- Produces: `register_link_routes(mcp: FastMCP, holder: DepsHolder) -> None` mounting `GET /link/start` and `GET /link/callback` via `@mcp.custom_route(path, methods=["GET"])` (Starlette request → Starlette response).

- [ ] **Step 1: Write the failing tests**

Test through ASGI — build a FastMCP server with a fake `ServerDeps` (conftest already builds ServerDeps with fakes for `test_mcp_server.py`; reuse that fixture), mount the routes, drive with `httpx.AsyncClient(transport=ASGITransport(app=mcp.http_app()))`, and mock WorkOS with respx:

```python
# tests/test_link_routes.py
"""Link flow web routes: state validation, redirect, callback outcomes."""

from __future__ import annotations

import httpx
import pytest
import respx
from httpx import ASGITransport

from gw2mcp.auth.linktoken import sign_state
from gw2mcp.mcpserver.app import create_server

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}}


@pytest.fixture
def linked_settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test"
    settings.public_base_url = "https://gw2.example.com"
    settings.link_signing_key = "sign-key"
    return settings


@pytest.fixture
async def client(server_deps, linked_settings):  # server_deps: the conftest fake-ServerDeps fixture
    server_deps.settings = linked_settings
    mcp = create_server(server_deps)
    transport = ASGITransport(app=mcp.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _state(key="sign-key"):
    import time

    return sign_state(key, "555", now=time.time(), ttl_s=600.0)


async def test_start_redirects_to_workos(client):
    resp = await client.get(f"/link/start?state={_state()}", follow_redirects=False)
    assert resp.status_code in (302, 307)
    assert resp.headers["location"].startswith(
        "https://api.workos.com/user_management/authorize?"
    )


async def test_start_bad_state_400(client):
    resp = await client.get("/link/start?state=garbage")
    assert resp.status_code == 400


@respx.mock
async def test_callback_success(client, monkeypatch):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    from gw2mcp.auth.persons import LinkOutcome
    from gw2mcp.mcpserver import link_routes

    async def fake_link(pool, discord_id, workos_id):
        assert discord_id == "555"
        assert workos_id == "user_01ABC"
        return LinkOutcome.LINKED

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    resp = await client.get(f"/link/callback?state={_state()}&code=CODE")
    assert resp.status_code == 200
    assert "Linked" in resp.text


@respx.mock
async def test_callback_exchange_failure_502(client):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(400, json={})
    )
    resp = await client.get(f"/link/callback?state={_state()}&code=BAD")
    assert resp.status_code == 502


async def test_callback_expired_state_400(client):
    token = sign_state("sign-key", "555", now=0.0, ttl_s=1.0)  # long expired
    resp = await client.get(f"/link/callback?state={token}&code=CODE")
    assert resp.status_code == 400
```

Adapt the `server_deps` fixture name to whatever `tests/conftest.py` actually provides for `test_mcp_server.py` (read it first); if the fake ServerDeps' `pool` is None that is fine — the persons call is monkeypatched, and the exchange-failure/state tests never reach the pool. Note route registration is conditional on link config (see Step 3), which is why the fixture sets the settings before `create_server`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_link_routes.py -v`
Expected: FAIL — module not found / 404s.

- [ ] **Step 3: Implement**

```python
# src/gw2mcp/mcpserver/link_routes.py
"""Discord-link web flow, mounted on the FastMCP HTTP app (no separate service).

/link/start validates our signed state and bounces to WorkOS AuthKit;
/link/callback exchanges the code and writes persons+identities in one
transaction. Errors render plain HTML pages — the user retries /link.
"""

from __future__ import annotations

import logging
import time

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from gw2mcp.auth import persons
from gw2mcp.auth.linktoken import verify_state
from gw2mcp.auth.persons import LinkOutcome
from gw2mcp.auth.workos_link import ExchangeError, authorize_url, exchange_code

logger = logging.getLogger(__name__)

_PAGE = "<html><body style='font-family:sans-serif'><h2>{title}</h2><p>{body}</p></body></html>"

_OUTCOME_PAGES = {
    LinkOutcome.LINKED: ("Linked!", "Your Discord account is now linked. You can close this tab."),
    LinkOutcome.ALREADY_LINKED: (
        "Already linked",
        "This Discord account is already linked. Use /unlink in Discord to change it.",
    ),
    LinkOutcome.PERSON_HAS_OTHER_DISCORD: (
        "Not linked",
        "That account is already linked to a different Discord user.",
    ),
}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=title, body=body), status_code=status)


def register_link_routes(mcp, holder) -> None:
    @mcp.custom_route("/link/start", methods=["GET"])
    async def link_start(request: Request) -> Response:
        deps = await holder.get()  # match the accessor tool modules use
        state = request.query_params.get("state", "")
        if verify_state(deps.settings.link_signing_key, state, now=time.time()) is None:
            return _page("Link expired", "Run /link in Discord again to get a fresh link.", 400)
        return RedirectResponse(authorize_url(deps.settings, state))

    @mcp.custom_route("/link/callback", methods=["GET"])
    async def link_callback(request: Request) -> Response:
        deps = await holder.get()
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        discord_id = verify_state(deps.settings.link_signing_key, state, now=time.time())
        if discord_id is None or not code:
            return _page("Link expired", "Run /link in Discord again to get a fresh link.", 400)
        try:
            user = await exchange_code(deps.http, deps.settings, code)
        except ExchangeError:
            logger.exception("workos code exchange failed")
            return _page("Something went wrong", "Sign-in could not be completed. Try /link again.", 502)
        try:
            outcome = await persons.link_discord(deps.pool, discord_id, user.id)
        except Exception:
            logger.exception("link transaction failed")
            return _page("Something went wrong", "Could not save the link. Try /link again.", 500)
        title, body = _OUTCOME_PAGES[outcome]
        return _page(title, body)
```

In `app.py`, extend `create_server` (and add a shared config predicate mirroring Task 8's `link_configured` — import it from `discord_bot` is wrong-direction; define it in `link_routes.py` and have `discord_bot` import from there to keep one source of truth. **Do that**: put `link_configured(settings)` in `link_routes.py`... but `link_routes` imports starlette which the Discord bot doesn't need — acceptable, both are installed. Simpler and dependency-clean: define `link_configured` in `src/gw2mcp/auth/workos_link.py` since both sides already import it, and update Task 8's import accordingly):

```python
def link_configured(settings: Settings) -> bool:
    """True iff every setting the /link flow needs is present."""
    return bool(
        settings.public_base_url
        and settings.link_signing_key
        and settings.workos_client_id
        and settings.workos_api_key
    )
```

→ final home: `workos_link.py`; `discord_bot.py` and `app.py` both import it from there (adjust Task 8 if it defined a local copy — delete the local copy).

`app.py`:

```python
from gw2mcp.auth.workos_link import link_configured
from gw2mcp.common.settings import get_settings
from gw2mcp.mcpserver.link_routes import register_link_routes


def create_server(deps: ServerDeps | None = None) -> FastMCP:
    settings = deps.settings if deps is not None else get_settings()
    mcp = FastMCP("gw2mcp", instructions=INSTRUCTIONS)
    holder = DepsHolder(deps)
    register_wiki_tools(mcp, holder)
    register_gw2api_tools(mcp, holder)
    if link_configured(settings):
        register_link_routes(mcp, holder)
    return mcp
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_link_routes.py tests/test_mcp_server.py -v`
Expected: PASS (link routes) and no regressions in the MCP server tests.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/link_routes.py src/gw2mcp/mcpserver/app.py src/gw2mcp/auth/workos_link.py src/gw2mcp/agent/adapters/discord_bot.py tests/test_link_routes.py
git commit -m "feat: /link/start + /link/callback routes on the FastMCP app"
```

---

### Task 10: OAuth-required HTTP MCP + person-gate middleware

**Files:**
- Create: `src/gw2mcp/mcpserver/person_gate.py`
- Modify: `src/gw2mcp/mcpserver/app.py` (auth provider + middleware)
- Test: `tests/test_person_gate.py`

**Interfaces:**
- Consumes: `AuthKitProvider` (`fastmcp.server.auth.providers.workos`), `get_access_token` (`fastmcp.server.dependencies`), `Middleware`/`MiddlewareContext` (`fastmcp.server.middleware`), `ToolError` (`fastmcp.exceptions`), `persons.get_or_create_by_workos_id` (Task 5), `mcp_tool_calls` table (Task 1).
- Produces:
  - `build_auth(settings) -> AuthKitProvider | None` in `app.py` — None when `mcp_auth_enabled` is False; **raises `ValueError` when enabled but `authkit_domain`/`public_base_url` missing** (fail-closed: never silently serve open).
  - `class PersonGateMiddleware(Middleware)` in `person_gate.py` — `on_call_tool`: no token → pass through (stdio/in-memory); token → get-or-create person by `sub` claim, prune + count `mcp_tool_calls` in the window, deny over `mcp_person_rate_max` or on any DB error via `ToolError`, else record the call and proceed.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_person_gate.py
"""MCP person gate: pass-through without token; per-person limit; fail-closed."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from gw2mcp.mcpserver import person_gate
from gw2mcp.mcpserver.person_gate import PersonGateMiddleware


class FakeToken:
    claims = {"sub": "user_01ABC"}


class FakePool:
    def __init__(self, count=0, raises=False):
        self._count = count
        self._raises = raises
        self.executed = []

    async def fetchrow(self, query, *args):
        self.executed.append((query, args))
        if self._raises:
            raise ConnectionError("db down")
        if "insert into persons" in query:
            return {"person_id": "00000000-0000-0000-0000-000000000001", "tier": "linked"}
        return {"n": self._count}

    async def execute(self, query, *args):
        self.executed.append((query, args))
        if self._raises:
            raise ConnectionError("db down")


class FakeDeps:
    def __init__(self, pool):
        from gw2mcp.common.settings import Settings

        self.pool = pool
        self.settings = Settings(_env_file=None)


class FakeHolder:
    def __init__(self, pool):
        self._deps = FakeDeps(pool)

    async def get(self):
        return self._deps


class FakeContext:
    class message:
        name = "wiki_search"


async def _call_next(context):
    return "TOOL_RESULT"


async def test_no_token_passes_through(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: None)
    mw = PersonGateMiddleware(FakeHolder(FakePool()))
    assert await mw.on_call_tool(FakeContext(), _call_next) == "TOOL_RESULT"


async def test_under_limit_allows_and_records(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=0)
    mw = PersonGateMiddleware(FakeHolder(pool))
    assert await mw.on_call_tool(FakeContext(), _call_next) == "TOOL_RESULT"
    assert any("insert into mcp_tool_calls" in q for q, _ in pool.executed)


async def test_over_limit_denies(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=10_000)
    mw = PersonGateMiddleware(FakeHolder(pool))
    with pytest.raises(ToolError):
        await mw.on_call_tool(FakeContext(), _call_next)


async def test_db_error_fails_closed(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    mw = PersonGateMiddleware(FakeHolder(FakePool(raises=True)))
    with pytest.raises(ToolError):
        await mw.on_call_tool(FakeContext(), _call_next)


async def test_no_pool_fails_closed(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    mw = PersonGateMiddleware(FakeHolder(None))
    with pytest.raises(ToolError):
        await mw.on_call_tool(FakeContext(), _call_next)
```

And `build_auth` tests appended to `tests/test_mcp_server.py` (or a new `tests/test_app_auth.py` if that file is crowded):

```python
import pytest

from gw2mcp.mcpserver.app import build_auth


def test_build_auth_disabled_returns_none(settings):
    assert build_auth(settings) is None


def test_build_auth_enabled_but_unconfigured_raises(settings):
    settings.mcp_auth_enabled = True
    with pytest.raises(ValueError):
        build_auth(settings)


def test_build_auth_configured_returns_provider(settings):
    settings.mcp_auth_enabled = True
    settings.authkit_domain = "https://x.authkit.app"
    settings.public_base_url = "https://gw2.example.com"
    assert build_auth(settings) is not None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_person_gate.py -v`
Expected: FAIL — module not found.

- [ ] **Step 3: Implement**

```python
# src/gw2mcp/mcpserver/person_gate.py
"""Per-person MCP tool-call gate (auth spec 2026-07-24).

Runs only when a WorkOS token is present (HTTP transport with auth enabled);
stdio/in-memory calls carry no token and pass through untouched. Aggregate
count over mcp_tool_calls, fail-closed on any DB problem — same philosophy
as the Discord AdmissionGate.
"""

from __future__ import annotations

import logging
import uuid

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware

from gw2mcp.auth import persons

logger = logging.getLogger(__name__)

_UNAVAILABLE = "Service temporarily unavailable — please try again later."
_RATE_LIMITED = "Rate limit exceeded — please try again later."

_COUNT_SQL = """
select count(*) as n from mcp_tool_calls
where person_id = $1 and created_at >= now() - make_interval(secs => $2)
"""


class PersonGateMiddleware(Middleware):
    def __init__(self, holder) -> None:
        self._holder = holder

    async def on_call_tool(self, context, call_next):
        token = get_access_token()
        if token is None:  # stdio / in-memory / auth disabled: local, trusted
            return await call_next(context)
        deps = await self._holder.get()
        pool = deps.pool
        if pool is None:
            raise ToolError(_UNAVAILABLE)
        sub = token.claims.get("sub")
        if not sub:
            raise ToolError(_UNAVAILABLE)
        s = deps.settings
        try:
            person = await persons.get_or_create_by_workos_id(pool, sub)
            pid = uuid.UUID(person.person_id)
            await pool.execute(
                "delete from mcp_tool_calls where created_at < now() - interval '7 days'"
            )
            row = await pool.fetchrow(_COUNT_SQL, pid, float(s.mcp_person_rate_window_s))
            if row["n"] >= s.mcp_person_rate_max:
                raise ToolError(_RATE_LIMITED)
            await pool.execute(
                "insert into mcp_tool_calls (person_id, tool) values ($1, $2)",
                pid,
                context.message.name,
            )
        except ToolError:
            raise
        except Exception:
            logger.exception("person gate failed; failing closed")
            raise ToolError(_UNAVAILABLE) from None
        return await call_next(context)
```

In `app.py`:

```python
from fastmcp.server.auth.providers.workos import AuthKitProvider

from gw2mcp.mcpserver.person_gate import PersonGateMiddleware


def build_auth(settings: Settings) -> AuthKitProvider | None:
    if not settings.mcp_auth_enabled:
        return None
    if not (settings.authkit_domain and settings.public_base_url):
        raise ValueError(
            "MCP_AUTH_ENABLED requires AUTHKIT_DOMAIN and PUBLIC_BASE_URL — refusing to serve open."
        )
    return AuthKitProvider(
        authkit_domain=settings.authkit_domain,
        base_url=settings.public_base_url,
    )
```

and in `create_server`, after building `holder`:

```python
    auth = build_auth(settings)
    mcp = FastMCP("gw2mcp", instructions=INSTRUCTIONS, auth=auth)
    ...
    if auth is not None:
        mcp.add_middleware(PersonGateMiddleware(holder))
```

(`FastMCP(...)` construction moves after `build_auth`; keep the register calls and conditional `register_link_routes` from Task 9. `Settings` import may already exist via deps typing — add if missing.)

- [ ] **Step 4: Run the full suite**

Run: `uv run pytest && uv run ruff check src tests`
Expected: all pass — in-memory agent/eval paths see `auth=None` + no-token pass-through, so nothing regresses.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/person_gate.py src/gw2mcp/mcpserver/app.py tests/test_person_gate.py tests/test_mcp_server.py
git commit -m "feat: OAuth-required HTTP MCP (AuthKitProvider) + per-person tool-call gate"
```

---

### Task 11: Docs, env template, and the user smoke checklist

**Files:**
- Modify: `.env.example` (add the new variables with comments)
- Modify: `README.md` (auth section)

**Interfaces:** none — documentation only.

- [ ] **Step 1: Extend `.env.example`**

Append (mirroring its existing comment style):

```bash
# --- WorkOS auth + unified identity (optional; spec docs/superpowers/specs/2026-07-24-workos-auth-design.md) ---
# WORKOS_CLIENT_ID=client_...
# WORKOS_API_KEY=sk_...
# AUTHKIT_DOMAIN=https://your-app.authkit.app
# PUBLIC_BASE_URL=https://your-public-host        # HTTPS origin of the HTTP MCP server
# LINK_SIGNING_KEY=                               # any long random string
# GW2_KEY_ENCRYPTION_KEY=                         # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# MCP_AUTH_ENABLED=false                          # true -> HTTP MCP requires OAuth (stdio unaffected)
```

- [ ] **Step 2: Add a README section**

Under the existing transport/run docs, add "### Authentication (optional)" covering: what turning on `MCP_AUTH_ENABLED` does (OAuth-required HTTP, stdio untouched), the Discord `/link` upgrade flow, and the WorkOS dashboard checklist:

1. Create an AuthKit application; note the AuthKit domain, client id, API key.
2. **Enable Dynamic Client Registration** (Applications → Configuration) — without it Claude/ChatGPT cannot self-register.
3. Add redirect URI `<PUBLIC_BASE_URL>/link/callback` (the link flow) in the Redirects tab.
4. Recommended: enable Resource Indicators (RFC 8707) and list the MCP resource URL so tokens carry the right `aud`.

- [ ] **Step 3: Run the full suite one last time, commit**

Run: `uv run pytest && uv run ruff check src tests`
Expected: all pass.

```bash
git add .env.example README.md
git commit -m "docs: WorkOS auth setup — env vars, dashboard checklist"
```

- [ ] **Step 4: Hand the user the smoke checklist (do not run these yourself)**

Post this checklist verbatim as the final report:

1. `supabase migration up` (applies poi_index, run_traces_provider, persons_identities).
2. Fill the new `.env` values; generate `LINK_SIGNING_KEY` and `GW2_KEY_ENCRYPTION_KEY`.
3. Restart the Discord bot (`uv run gw2mcp-discord`); in Discord: `/whoami` (expect unlinked copy) → `/link` → complete AuthKit sign-up → `/whoami` (expect tier `linked`) → `/setkey` → `/gw2 <question>` (expect linked-tier limits) → `/unlink`.
4. Set `MCP_AUTH_ENABLED=true`, run `gw2mcp-server --transport http` behind the HTTPS origin, connect Claude (remote MCP) and confirm the OAuth prompt appears and tools work; confirm an unauthenticated `curl` to the MCP endpoint gets 401.
5. Check `run_traces.person_id` is populated for linked `/gw2` runs and `mcp_tool_calls` rows appear for remote MCP calls.

---

## Self-Review Notes (already applied)

- Spec coverage: persons/identities/migration (T1, T5), link flow (T2, T4, T8, T9), MCP OAuth + resolver + per-person MCP limits (T10), gating tiers + person aggregation (T6), person_id in traces (T7), GW2 key crypto + /setkey (T3, T8), error-handling asymmetries (T6 fail-closed, T9 error pages, T10 ToolError, T3 decrypt-None), config (T1), docs/dashboard steps (T11). Out-of-scope items (account-aware tools, Approach C, merges, admin UI) have no tasks — intentional.
- `link_configured` lives in ONE place: `auth/workos_link.py` (Task 9 corrects Task 8 if a local copy was made first — final state has a single definition).
- Known deliberate deviation from spec wording: MCP per-person limits use a small `mcp_tool_calls` table (not `run_traces`) because MCP tool calls are not agent runs; it keeps the aggregate-query, fail-closed style the spec mandates.
- Two verification points intentionally deferred to implementation time (marked in tasks): the `DepsHolder` accessor name (Task 9) and the exact conftest fixture names for fake ServerDeps / fake interactions (Tasks 8, 9).
