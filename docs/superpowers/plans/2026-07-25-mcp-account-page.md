# /account Page + /link Confirmation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Browser-based GW2 API key management for MCP users (`/account` page + `account_info` tool), preceded by the `/link` confirmation fix that closes the confused-deputy gap in the existing Discord link flow.

**Architecture:** All browser routes live on the existing FastMCP HTTP app. Signed HMAC tokens (`auth/linktoken.py`, generalized with a `purpose` field) carry all state — no server-side sessions. A shared `mcpserver/webutil.py` provides hygiene headers (no-store/no-referrer/CSP), nonce cookies for browser binding, and Origin checks. `/link/callback` stops writing and renders a confirmation page; the write moves to `POST /link/confirm`. `/account` uses AuthKit login → signed session cookie → key form validated against GW2 `/v2/tokeninfo`.

**Tech Stack:** Python 3.12, FastMCP custom routes (Starlette), httpx + respx (tests), asyncpg, cryptography (Fernet), pytest. Run everything with `uv run`.

**Spec:** `docs/superpowers/specs/2026-07-25-mcp-account-page-design.md` — read it before starting any task.

## Global Constraints

- The GW2 API key must NEVER appear in: logs, traces, HTML responses, query strings, or LLM-visible tool output. Tokeninfo calls use `Authorization: Bearer` header only.
- Every `/link` and `/account` HTML/redirect response carries `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'` (use `webutil.page`/`webutil.redirect` — never raw `HTMLResponse`).
- Every value interpolated into HTML goes through `html.escape` at the interpolation point.
- Fail closed: any DB/exchange failure → generic error page (details only in server logs), nothing written.
- Token purposes are exact strings: `link`, `link-confirm`, `account`, `account-session`, `account-csrf`, `account-flash`.
- Cookie names are exact strings: `gw2mcp_link_nonce`, `gw2mcp_account_nonce`, `gw2mcp_account_session`, `gw2mcp_account_flash`.
- Commit after every task (steps say when). Run the FULL suite (`uv run pytest -q`) before each commit; all tests green.

---

### Task 1: Purpose-scoped tokens in `linktoken.py`

The current `sign_state`/`verify_state` carry a bare Discord id with no purpose field. Replace them with `sign_token`/`verify_token` carrying `{"p": purpose, "d": {...dict...}, "exp": ...}` so tokens for different flows are non-interchangeable, and update both call sites. The Discord bot's state gains the user's display name (needed by Task 3's confirmation page).

**Files:**
- Rewrite: `src/gw2mcp/auth/linktoken.py`
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py:158` (the `sign_state` call in `handle_link`)
- Modify: `src/gw2mcp/mcpserver/link_routes.py` (both `verify_state` calls — minimal interim update; Task 3 rewrites this file fully)
- Rewrite test: `tests/test_linktoken.py`
- Modify tests: `tests/test_link_routes.py` (the `_state` helper), `tests/test_discord_bot.py` (fake user gains `display_name`; link test asserts name in state)

**Interfaces:**
- Produces: `sign_token(key: str, purpose: str, data: dict, *, now: float, ttl_s: float) -> str` and `verify_token(key: str, purpose: str, token: str, *, now: float) -> dict | None`. Every later task mints/verifies tokens through these two functions. `sign_state`/`verify_state` are deleted.
- Link state data shape (Tasks 1–3 agree on this): `{"discord_id": "<snowflake str>", "name": "<display name str>"}`.

- [ ] **Step 1: Rewrite the linktoken tests**

Replace the entire contents of `tests/test_linktoken.py`:

```python
"""Purpose-scoped HMAC tokens: round-trip, expiry, tamper, purpose confusion."""

from __future__ import annotations

from gw2mcp.auth.linktoken import sign_token, verify_token

KEY = "test-signing-key"


def test_round_trip():
    token = sign_token(KEY, "link", {"discord_id": "123456789"}, now=1000.0, ttl_s=600.0)
    assert verify_token(KEY, "link", token, now=1500.0) == {"discord_id": "123456789"}


def test_expired_token_rejected():
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    assert verify_token(KEY, "link", token, now=1601.0) is None


def test_wrong_key_rejected():
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    assert verify_token("other-key", "link", token, now=1100.0) is None


def test_purpose_mismatch_rejected():
    """The token-confusion fix: a link state token must never verify as an
    account session (or any other purpose)."""
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    assert verify_token(KEY, "account-session", token, now=1100.0) is None
    assert verify_token(KEY, "account", token, now=1100.0) is None


def test_tampered_payload_rejected():
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    payload, sig = token.rsplit(".", 1)
    forged = payload[:-2] + "xx." + sig
    assert verify_token(KEY, "link", forged, now=1100.0) is None


def test_garbage_rejected():
    assert verify_token(KEY, "link", "", now=0.0) is None
    assert verify_token(KEY, "link", "not-a-token", now=0.0) is None
    assert verify_token(KEY, "link", "a.b.c.d", now=0.0) is None


def test_non_dict_data_rejected():
    import base64
    import hashlib
    import hmac
    import json

    payload = base64.urlsafe_b64encode(
        json.dumps({"p": "link", "d": "not-a-dict", "exp": 9999999999}).encode()
    ).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(
        hmac.new(KEY.encode(), payload.encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    assert verify_token(KEY, "link", f"{payload}.{sig}", now=0.0) is None
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_linktoken.py -v`
Expected: FAIL — `ImportError: cannot import name 'sign_token'`

- [ ] **Step 3: Rewrite `src/gw2mcp/auth/linktoken.py`**

Replace the entire file:

```python
"""HMAC-signed, purpose-scoped tokens for browser flows (/link, /account).

Format: base64url(json payload).base64url(hmac-sha256), payload
{"p": purpose, "d": {...}, "exp": epoch}. The purpose lives INSIDE the signed
payload so tokens minted for one flow can never be replayed into another
(link state vs account session vs CSRF) — one signing key backs them all.
No server-side session storage. Clock is injected (`now`) so expiry is
testable.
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


def sign_token(key: str, purpose: str, data: dict, *, now: float, ttl_s: float) -> str:
    payload = _b64e(json.dumps({"p": purpose, "d": data, "exp": now + ttl_s}).encode())
    return f"{payload}.{_sig(key, payload)}"


def verify_token(key: str, purpose: str, token: str, *, now: float) -> dict | None:
    try:
        payload, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sig(key, payload)):
            return None
        obj = json.loads(_b64d(payload))
        if obj.get("p") != purpose:
            return None
        if now > float(obj["exp"]):
            return None
        data = obj["d"]
        return data if isinstance(data, dict) else None
    except Exception:
        return None
```

- [ ] **Step 4: Update the Discord bot call site**

In `src/gw2mcp/agent/adapters/discord_bot.py`, change the import of `sign_state` to `sign_token`, and in `handle_link` replace:

```python
    state = sign_state(s.link_signing_key, user_id, now=time.time(), ttl_s=s.link_state_ttl_s)
```

with:

```python
    display_name = str(getattr(interaction.user, "display_name", None) or user_id)
    state = sign_token(
        s.link_signing_key,
        "link",
        {"discord_id": user_id, "name": display_name},
        now=time.time(),
        ttl_s=s.link_state_ttl_s,
    )
```

- [ ] **Step 5: Interim update of `link_routes.py` call sites**

(Task 3 rewrites this file; this step only keeps the suite green.) In `src/gw2mcp/mcpserver/link_routes.py`, change the import to `verify_token`, and replace both verify calls. In `link_start`:

```python
        data = verify_token(deps.settings.link_signing_key, "link", state, now=time.time())
        if data is None or "discord_id" not in data:
            return _page("Link expired", "Run /link in Discord again to get a fresh link.", 400)
        return RedirectResponse(authorize_url(deps.settings, state))
```

In `link_callback`:

```python
        data = verify_token(deps.settings.link_signing_key, "link", state, now=time.time())
        if data is None or "discord_id" not in data or not code:
            return _page("Link expired", "Run /link in Discord again to get a fresh link.", 400)
```

and pass `data["discord_id"]` where `discord_id` was used in the `link_discord` call.

- [ ] **Step 6: Update dependent tests**

In `tests/test_link_routes.py`, replace the `_state` helper:

```python
def _state(key="sign-key"):
    import time

    from gw2mcp.auth.linktoken import sign_token

    return sign_token(key, "link", {"discord_id": "555", "name": "tester"}, now=time.time(), ttl_s=600.0)
```

and remove the now-unused `from gw2mcp.auth.linktoken import sign_state` import.

In `tests/test_discord_bot.py`: find the fake user object used by the `/link` tests (grep for `handle_link`); give the fake user a `display_name = "tester"` attribute. If a link test decodes or asserts on the state token, update it to verify via `verify_token(key, "link", state, now=...)` and assert `data == {"discord_id": ..., "name": "tester"}`.

- [ ] **Step 7: Run the full suite**

Run: `uv run pytest -q`
Expected: all green. If `test_discord_bot.py` fails on a missing `display_name`, fix the fake (Step 6), not the production code — `handle_link` already falls back via `getattr`.

- [ ] **Step 8: Commit**

```bash
git add -A src tests
git commit -m "feat: purpose-scoped signed tokens (token-confusion fix)"
```

---

### Task 2: `webutil.py` — hygiene headers, nonce cookies, Origin check

**Files:**
- Create: `src/gw2mcp/mcpserver/webutil.py`
- Create test: `tests/test_webutil.py`

**Interfaces:**
- Produces (consumed by Tasks 3, 5, 6):
  - `page(body_html: str, status: int = 200) -> HTMLResponse` — wraps body in the standard HTML shell, applies `SECURITY_HEADERS`. Caller escapes all interpolations.
  - `redirect(url: str, status: int = 303) -> RedirectResponse` — applies `SECURITY_HEADERS`.
  - `new_nonce() -> str`, `nonce_hash(nonce: str) -> str` (sha256 hexdigest)
  - `cookie_secure(settings: Settings) -> bool` — True iff `public_base_url` starts with `https`
  - `set_nonce_cookie(resp, name: str, nonce: str, settings, max_age: int) -> None`
  - `delete_cookie(resp, name: str) -> None`
  - `origin_ok(request, settings) -> bool` — True when no `Origin` header; else exact match against `public_base_url`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_webutil.py`:

```python
"""Browser-route helpers: hygiene headers, nonce hashing, origin check."""

from __future__ import annotations

from starlette.requests import Request

from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver import webutil


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _request(headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": "POST", "headers": raw, "query_string": b""})


def test_page_carries_hygiene_headers():
    resp = webutil.page("<h2>hi</h2>")
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    assert resp.status_code == 200


def test_redirect_carries_hygiene_headers_and_303():
    resp = webutil.redirect("/account")
    assert resp.status_code == 303
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["location"] == "/account"


def test_nonce_hash_deterministic_and_hex():
    n = webutil.new_nonce()
    assert webutil.nonce_hash(n) == webutil.nonce_hash(n)
    assert len(webutil.nonce_hash(n)) == 64
    assert webutil.nonce_hash("a") != webutil.nonce_hash("b")


def test_cookie_secure_follows_scheme():
    assert webutil.cookie_secure(_settings(public_base_url="https://gw2.example.com")) is True
    assert webutil.cookie_secure(_settings(public_base_url="http://127.0.0.1:8720")) is False


def test_set_nonce_cookie_attributes():
    resp = webutil.page("x")
    webutil.set_nonce_cookie(resp, "gw2mcp_link_nonce", "NONCE", _settings(public_base_url="https://x.example"), 600)
    cookie = resp.headers["set-cookie"]
    assert "gw2mcp_link_nonce=NONCE" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=lax" in cookie.lower() or "samesite=lax" in cookie.lower()


def test_origin_ok():
    s = _settings(public_base_url="https://gw2.example.com")
    assert webutil.origin_ok(_request({}), s) is True  # no header: browser didn't send one
    assert webutil.origin_ok(_request({"origin": "https://gw2.example.com"}), s) is True
    assert webutil.origin_ok(_request({"origin": "https://evil.example.com"}), s) is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_webutil.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'gw2mcp.mcpserver.webutil'`

- [ ] **Step 3: Create `src/gw2mcp/mcpserver/webutil.py`**

```python
"""Shared browser-route helpers for /link and /account pages.

Every HTML/redirect response in those flows goes through page()/redirect() so
secret-adjacent pages are never cached, never leak referrers, and carry a
restrictive CSP. Nonce cookies bind an OAuth round-trip to the browser that
started it (login-CSRF defense); origin_ok is one layer of the POST CSRF
check.
"""

from __future__ import annotations

import hashlib
import secrets

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from gw2mcp.common.settings import Settings

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
}

_PAGE = "<html><body style='font-family:sans-serif'>{body}</body></html>"


def page(body_html: str, status: int = 200) -> HTMLResponse:
    """body_html must already be html.escape()d at every interpolation point."""
    return HTMLResponse(_PAGE.format(body=body_html), status_code=status, headers=SECURITY_HEADERS)


def redirect(url: str, status: int = 303) -> RedirectResponse:
    return RedirectResponse(url, status_code=status, headers=SECURITY_HEADERS)


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


def nonce_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def cookie_secure(settings: Settings) -> bool:
    # Secure cookies break plain-http local dev (127.0.0.1); production is https.
    return settings.public_base_url.startswith("https")


def set_nonce_cookie(
    resp: Response, name: str, nonce: str, settings: Settings, max_age: int
) -> None:
    resp.set_cookie(
        name,
        nonce,
        max_age=max_age,
        httponly=True,
        secure=cookie_secure(settings),
        samesite="lax",
        path="/",
    )


def delete_cookie(resp: Response, name: str) -> None:
    resp.delete_cookie(name, path="/")


def origin_ok(request: Request, settings: Settings) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True
    return origin.rstrip("/") == settings.public_base_url.rstrip("/")
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_webutil.py -v`
Expected: PASS (all 7)

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/webutil.py tests/test_webutil.py
git commit -m "feat: webutil — hygiene headers, nonce cookies, origin check"
```

---

### Task 3: `/link` confirmation flow

Rewrite `link_routes.py`: `/link/start` binds the browser with a nonce cookie and re-signs an augmented state; `/link/callback` exchanges the code but writes nothing — it renders a confirmation page naming both identities; new `POST /link/confirm` performs the write.

**Files:**
- Rewrite: `src/gw2mcp/mcpserver/link_routes.py`
- Rewrite test: `tests/test_link_routes.py`

**Interfaces:**
- Consumes: `sign_token`/`verify_token` (Task 1), `webutil.*` (Task 2), existing `persons.link_discord`, `workos_link.authorize_url`/`exchange_code`.
- Produces: routes `GET /link/start`, `GET /link/callback`, `POST /link/confirm`; cookie `gw2mcp_link_nonce`. Registration signature `register_link_routes(mcp, holder)` unchanged (app.py untouched).
- Token shapes: augmented link state `{"discord_id", "name", "nh"}` (purpose `link`); confirm token `{"discord_id", "name", "workos_id", "email", "nh"}` (purpose `link-confirm`). A bot-minted state (no `"nh"`) is rejected at the callback — only `/link/start` can add `"nh"`, so start cannot be skipped.

- [ ] **Step 1: Rewrite the link-route tests**

Replace the entire contents of `tests/test_link_routes.py`:

```python
"""/link web flow: browser binding, confirmation page, write only on confirm."""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from httpx import ASGITransport

from gw2mcp.auth.linktoken import sign_token
from gw2mcp.mcpserver.app import create_server

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}}
SIGN_KEY = "sign-key"


@pytest.fixture
def linked_settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test"
    settings.public_base_url = "https://gw2.example.com"
    settings.link_signing_key = SIGN_KEY
    return settings


@pytest.fixture
async def client(server_deps, linked_settings):
    server_deps.settings = linked_settings
    mcp = create_server(server_deps)
    transport = ASGITransport(app=mcp.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="https://gw2.example.com") as c:
        yield c


def _bot_state():
    return sign_token(
        SIGN_KEY, "link", {"discord_id": "555", "name": "tester"}, now=time.time(), ttl_s=600.0
    )


async def _start(client):
    """Run /link/start; the client jar now holds the nonce cookie. Returns the
    augmented state parsed out of the AuthKit redirect URL."""
    resp = await client.get(f"/link/start?state={_bot_state()}", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)
    location = resp.headers["location"]
    assert location.startswith("https://api.workos.com/user_management/authorize?")
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(location).query)["state"][0]


async def test_start_sets_nonce_cookie_and_redirects(client):
    await _start(client)
    assert client.cookies.get("gw2mcp_link_nonce")


async def test_start_bad_state_400(client):
    resp = await client.get("/link/start?state=garbage")
    assert resp.status_code == 400
    assert resp.headers["cache-control"] == "no-store"


async def test_callback_rejects_bot_state_without_nh(client):
    """Skipping /link/start (no nonce binding) must fail."""
    resp = await client.get(f"/link/callback?state={_bot_state()}&code=CODE")
    assert resp.status_code == 400


@respx.mock
async def test_callback_renders_confirm_and_writes_nothing(client, monkeypatch):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append((discord_id, workos_id))

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    state = await _start(client)
    resp = await client.get(f"/link/callback?state={state}&code=CODE")
    assert resp.status_code == 200
    assert "tester" in resp.text
    assert "p@example.com" in resp.text
    assert "/link/confirm" in resp.text
    assert called == []  # callback must not write


@respx.mock
async def test_callback_without_nonce_cookie_400(client):
    """Login-CSRF: a valid state/code redeemed in a browser that didn't start
    the flow must fail."""
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    state = await _start(client)
    client.cookies.clear()  # "victim's browser"
    resp = await client.get(f"/link/callback?state={state}&code=CODE")
    assert resp.status_code == 400


@respx.mock
async def _confirm_token(client):
    """Drive start+callback, return the confirm token from the rendered form."""
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    state = await _start(client)
    resp = await client.get(f"/link/callback?state={state}&code=CODE")
    import re

    match = re.search(r"name='token' value='([^']+)'", resp.text)
    assert match, resp.text
    return match.group(1)


async def test_confirm_happy_path_links(client, monkeypatch):
    from gw2mcp.auth.persons import LinkOutcome
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append((discord_id, workos_id))
        return LinkOutcome.LINKED

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    resp = await client.post("/link/confirm", data={"token": token})
    assert resp.status_code == 200
    assert "Linked" in resp.text
    assert called == [("555", "user_01ABC")]


async def test_confirm_bad_origin_403(client, monkeypatch):
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append(1)

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    resp = await client.post(
        "/link/confirm", data={"token": token}, headers={"origin": "https://evil.example.com"}
    )
    assert resp.status_code == 403
    assert called == []


async def test_confirm_without_nonce_cookie_400(client, monkeypatch):
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append(1)

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    client.cookies.clear()
    resp = await client.post("/link/confirm", data={"token": token})
    assert resp.status_code == 400
    assert called == []


async def test_confirm_replay_after_success_fails(client, monkeypatch):
    """The happy path deletes the nonce cookie; replaying the confirm token
    afterwards must fail."""
    from gw2mcp.auth.persons import LinkOutcome
    from gw2mcp.mcpserver import link_routes

    async def fake_link(pool, discord_id, workos_id):
        return LinkOutcome.LINKED

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    first = await client.post("/link/confirm", data={"token": token})
    assert first.status_code == 200
    second = await client.post("/link/confirm", data={"token": token})
    assert second.status_code == 400


@respx.mock
async def test_callback_exchange_failure_502(client):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(400, json={})
    )
    state = await _start(client)
    resp = await client.get(f"/link/callback?state={state}&code=BAD")
    assert resp.status_code == 502


async def test_callback_expired_state_400(client):
    token = sign_token(SIGN_KEY, "link", {"discord_id": "555", "name": "t", "nh": "x"}, now=0.0, ttl_s=1.0)
    resp = await client.get(f"/link/callback?state={token}&code=CODE")
    assert resp.status_code == 400
```

Note: `_confirm_token` uses `@respx.mock` as a helper — if respx complains about nesting when a test also uses the decorator, move the `respx.post(...)` mock into the helper body using `respx.mock` as a context manager instead. The assertion intent is what matters.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_link_routes.py -v`
Expected: FAIL — nonce cookie not set, callback still writes, `/link/confirm` 404.

- [ ] **Step 3: Rewrite `src/gw2mcp/mcpserver/link_routes.py`**

Replace the entire file:

```python
"""Discord-link web flow with explicit confirmation (spec 2026-07-25).

/link/start validates the bot-minted state, binds the flow to this browser
with a nonce cookie, and bounces to WorkOS AuthKit. /link/callback exchanges
the code but WRITES NOTHING — it renders a confirmation page naming both
identities. POST /link/confirm performs the write. This closes the old
confused-deputy: the state carries the Discord id, so a victim signing in on
an attacker's URL used to attach the attacker's Discord to their person;
now they see the attacker's Discord name and can decline.
"""

from __future__ import annotations

import html
import logging
import time

from starlette.requests import Request
from starlette.responses import Response

from gw2mcp.auth import persons
from gw2mcp.auth.linktoken import sign_token, verify_token
from gw2mcp.auth.persons import LinkOutcome
from gw2mcp.auth.workos_link import ExchangeError, authorize_url, exchange_code
from gw2mcp.mcpserver import webutil
from gw2mcp.mcpserver.deps import DepsHolder

logger = logging.getLogger(__name__)

NONCE_COOKIE = "gw2mcp_link_nonce"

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

_EXPIRED = ("Link expired", "Run /link in Discord again to get a fresh link.")


def _simple(title: str, body: str, status: int = 200) -> Response:
    return webutil.page(f"<h2>{html.escape(title)}</h2><p>{html.escape(body)}</p>", status)


def register_link_routes(mcp, holder: DepsHolder) -> None:
    @mcp.custom_route("/link/start", methods=["GET"])
    async def link_start(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        state = request.query_params.get("state", "")
        data = verify_token(s.link_signing_key, "link", state, now=time.time())
        if data is None or "discord_id" not in data:
            return _simple(*_EXPIRED, 400)
        nonce = webutil.new_nonce()
        augmented = sign_token(
            s.link_signing_key,
            "link",
            {
                "discord_id": data["discord_id"],
                "name": data.get("name", ""),
                "nh": webutil.nonce_hash(nonce),
            },
            now=time.time(),
            ttl_s=s.link_state_ttl_s,
        )
        resp = webutil.redirect(authorize_url(s, augmented), 307)
        webutil.set_nonce_cookie(resp, NONCE_COOKIE, nonce, s, int(s.link_state_ttl_s))
        return resp

    @mcp.custom_route("/link/callback", methods=["GET"])
    async def link_callback(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        data = verify_token(s.link_signing_key, "link", state, now=time.time())
        nonce = request.cookies.get(NONCE_COOKIE, "")
        if (
            data is None
            or not code
            or "nh" not in data
            or not nonce
            or webutil.nonce_hash(nonce) != data["nh"]
        ):
            return _simple(*_EXPIRED, 400)
        try:
            user = await exchange_code(deps.http, s, code)
        except ExchangeError:
            logger.exception("workos code exchange failed")
            return _simple(
                "Something went wrong", "Sign-in could not be completed. Try /link again.", 502
            )
        confirm = sign_token(
            s.link_signing_key,
            "link-confirm",
            {
                "discord_id": data["discord_id"],
                "name": data.get("name", ""),
                "workos_id": user.id,
                "email": user.email or "",
                "nh": data["nh"],
            },
            now=time.time(),
            ttl_s=s.link_state_ttl_s,
        )
        name = html.escape(data.get("name", "") or "unknown")
        snowflake = html.escape(data["discord_id"])
        email = html.escape(user.email or user.id)
        return webutil.page(
            "<h2>Confirm link</h2>"
            f"<p>Link Discord account <strong>@{name}</strong> (<code>{snowflake}</code>) "
            f"to <strong>{email}</strong>?</p>"
            "<form method='post' action='/link/confirm'>"
            f"<input type='hidden' name='token' value='{html.escape(confirm)}'>"
            "<button type='submit'>Confirm</button></form>"
            "<p>If you did not start this from your own Discord account, close this tab.</p>"
        )

    @mcp.custom_route("/link/confirm", methods=["POST"])
    async def link_confirm(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        if not webutil.origin_ok(request, s):
            return _simple("Request rejected", "Please run /link again.", 403)
        form = await request.form()
        data = verify_token(
            s.link_signing_key, "link-confirm", str(form.get("token", "")), now=time.time()
        )
        nonce = request.cookies.get(NONCE_COOKIE, "")
        if data is None or not nonce or webutil.nonce_hash(nonce) != data.get("nh"):
            return _simple(*_EXPIRED, 400)
        try:
            outcome = await persons.link_discord(deps.pool, data["discord_id"], data["workos_id"])
        except Exception:
            logger.exception("link transaction failed")
            return _simple("Something went wrong", "Could not save the link. Try /link again.", 500)
        title, body = _OUTCOME_PAGES[outcome]
        resp = _simple(title, body)
        webutil.delete_cookie(resp, NONCE_COOKIE)
        return resp
```

- [ ] **Step 4: Run the link-route tests**

Run: `uv run pytest tests/test_link_routes.py -v`
Expected: PASS (all)

- [ ] **Step 5: Run the full suite**

Run: `uv run pytest -q`
Expected: all green.

- [ ] **Step 6: Commit**

```bash
git add src/gw2mcp/mcpserver/link_routes.py tests/test_link_routes.py
git commit -m "feat: /link confirmation page — no write without explicit confirm"
```

---

### Task 4: `persons.has_discord_link` helper

**Files:**
- Modify: `src/gw2mcp/auth/persons.py` (append one function)
- Modify test: `tests/test_persons.py` (append tests, following that file's existing fake-pool pattern — read it first)

**Interfaces:**
- Produces: `async def has_discord_link(pool, person_id: str) -> bool` — consumed by Tasks 5 and 7.

- [ ] **Step 1: Write the failing test**

Read `tests/test_persons.py` to see its existing pool fake, then append tests matching that pattern. The behavior to pin:

```python
async def test_has_discord_link_true():
    pool = FakePool(row={"one": 1})  # adapt to the file's existing fake
    assert await persons.has_discord_link(pool, "00000000-0000-0000-0000-000000000001") is True


async def test_has_discord_link_false():
    pool = FakePool(row=None)
    assert await persons.has_discord_link(pool, "00000000-0000-0000-0000-000000000001") is False
```

If the file's fake pool differs (e.g. queues rows per call), adapt the construction — the assertions stay the same.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_persons.py -v -k has_discord_link`
Expected: FAIL — `AttributeError: module ... has no attribute 'has_discord_link'`

- [ ] **Step 3: Implement**

Append to `src/gw2mcp/auth/persons.py`:

```python
async def has_discord_link(pool, person_id: str) -> bool:
    row = await pool.fetchrow(
        "select 1 as one from identities where provider = 'discord' and person_id = $1",
        uuid.UUID(person_id),
    )
    return row is not None
```

- [ ] **Step 4: Run tests, then full suite**

Run: `uv run pytest tests/test_persons.py -v` then `uv run pytest -q`
Expected: PASS / all green.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/auth/persons.py tests/test_persons.py
git commit -m "feat: persons.has_discord_link"
```

---

### Task 5: `/account` login flow — `account_configured`, `GET /account`, `GET /account/callback`

**Files:**
- Create: `src/gw2mcp/mcpserver/account_routes.py`
- Modify: `src/gw2mcp/common/settings.py` (add `account_session_ttl_s: float = 1800.0` next to `link_state_ttl_s`)
- Modify: `src/gw2mcp/auth/workos_link.py` (`authorize_url` gains a `path` parameter)
- Modify: `src/gw2mcp/mcpserver/app.py` (register account routes)
- Create test: `tests/test_account_routes.py`
- Modify test: `tests/test_link_routes.py` (fixture gains a valid Fernet key — required once `account_configured` runs at startup)
- Modify test: `tests/test_workos_link.py` (cover `authorize_url` path parameter)

**Interfaces:**
- Consumes: `sign_token`/`verify_token`, `webutil.*`, `persons.get_or_create_by_workos_id`/`has_gw2_key`/`has_discord_link`, `exchange_code`.
- Produces (consumed by Task 6): module `account_routes` with `NONCE_COOKIE = "gw2mcp_account_nonce"`, `SESSION_COOKIE = "gw2mcp_account_session"`, `FLASH_COOKIE = "gw2mcp_account_flash"`, `account_configured(settings) -> bool` (raises `ValueError` on bad Fernet), `register_account_routes(mcp, holder)`, and internal helpers `_session(request, settings) -> dict | None` and `_simple(title, body, status)` — Task 6 adds `POST /account/key` to this same module.
- Session token data shape: `{"workos_id": str, "email": str, "jti": str}` (purpose `account-session`). Account state: `{"nh": str}` (purpose `account`). CSRF: `{"jti": str}` (purpose `account-csrf`). Flash: `{"msg": str}` (purpose `account-flash`).
- `authorize_url(settings, state, path="/link/callback")` — existing call sites keep the default; account routes pass `path="/account/callback"`.

- [ ] **Step 1: Extend `authorize_url` (test first)**

Append to `tests/test_workos_link.py` (match its existing style — read it first):

```python
def test_authorize_url_custom_redirect_path():
    from gw2mcp.auth.workos_link import authorize_url

    s = Settings(  # adapt to however the file builds Settings
        _env_file=None,
        workos_client_id="client_123",
        public_base_url="https://gw2.example.com",
    )
    url = authorize_url(s, "STATE", path="/account/callback")
    assert "redirect_uri=https%3A%2F%2Fgw2.example.com%2Faccount%2Fcallback" in url
```

Run: `uv run pytest tests/test_workos_link.py -v -k custom_redirect` — expect FAIL. Then in `src/gw2mcp/auth/workos_link.py` change:

```python
def redirect_uri(settings: Settings, path: str = "/link/callback") -> str:
    return f"{settings.public_base_url.rstrip('/')}{path}"


def authorize_url(settings: Settings, state: str, path: str = "/link/callback") -> str:
    query = urlencode(
        {
            "client_id": settings.workos_client_id,
            "redirect_uri": redirect_uri(settings, path),
            "response_type": "code",
            "provider": "authkit",
            "state": state,
        }
    )
    return f"{WORKOS_API}/user_management/authorize?{query}"
```

Run the file's tests again — expect PASS.

- [ ] **Step 2: Add the settings field**

In `src/gw2mcp/common/settings.py`, directly after `link_state_ttl_s: float = 600.0`, add:

```python
    account_session_ttl_s: float = 1800.0  # /account browser session lifetime
```

- [ ] **Step 3: Write the failing route tests**

Create `tests/test_account_routes.py`:

```python
"""/account login flow: nonce binding, session establishment, startup gate."""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from httpx import ASGITransport

from gw2mcp.auth.linktoken import sign_token, verify_token
from gw2mcp.mcpserver.account_routes import account_configured
from gw2mcp.mcpserver.app import create_server

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}}
SIGN_KEY = "sign-key"


@pytest.fixture
def account_settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test"
    settings.public_base_url = "https://gw2.example.com"
    settings.link_signing_key = SIGN_KEY
    settings.gw2_key_encryption_key = Fernet.generate_key().decode()
    return settings


@pytest.fixture
async def client(server_deps, account_settings):
    server_deps.settings = account_settings
    mcp = create_server(server_deps)
    transport = ASGITransport(app=mcp.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="https://gw2.example.com") as c:
        yield c


class FakePersonsPool:
    """Just enough asyncpg.Pool surface for persons.* helpers."""

    def __init__(self):
        self.keys: dict[str, bytes | None] = {}

    async def fetchrow(self, query, *args):
        if "insert into persons" in query:
            return {"person_id": "00000000-0000-0000-0000-000000000001", "tier": "linked"}
        if "gw2_api_key_ciphertext is not null" in query:
            return {"has_key": bool(self.keys.get("k"))}
        if "from identities" in query:
            return None  # not discord-linked
        raise AssertionError(f"unexpected query: {query}")

    async def execute(self, query, *args):
        if "update persons set gw2_api_key_ciphertext" in query:
            self.keys["k"] = args[1]
            return "UPDATE 1"
        raise AssertionError(f"unexpected query: {query}")


@pytest.fixture
def pool(server_deps):
    p = FakePersonsPool()
    server_deps.pool = p
    return p


def test_account_configured_false_when_link_unconfigured(settings):
    assert account_configured(settings) is False


def test_account_configured_true_with_valid_fernet(account_settings):
    assert account_configured(account_settings) is True


def test_account_configured_raises_on_bad_fernet(account_settings):
    account_settings.gw2_key_encryption_key = "not-a-fernet-key"
    with pytest.raises(ValueError):
        account_configured(account_settings)


def test_create_server_raises_on_bad_fernet(server_deps, account_settings):
    account_settings.gw2_key_encryption_key = ""
    server_deps.settings = account_settings
    with pytest.raises(ValueError):
        create_server(server_deps)


async def test_signed_out_redirects_to_authkit_with_nonce(client):
    resp = await client.get("/account", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)
    assert resp.headers["location"].startswith(
        "https://api.workos.com/user_management/authorize?"
    )
    assert "account%2Fcallback" in resp.headers["location"]
    assert client.cookies.get("gw2mcp_account_nonce")
    assert resp.headers["cache-control"] == "no-store"


async def _login(client):
    """Full login: /account redirect → callback with mocked exchange.
    Leaves a session cookie in the jar."""
    resp = await client.get("/account", follow_redirects=False)
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    with respx.mock:
        respx.post("https://api.workos.com/user_management/authenticate").mock(
            return_value=httpx.Response(200, json=AUTH_JSON)
        )
        cb = await client.get(f"/account/callback?state={state}&code=CODE", follow_redirects=False)
    assert cb.status_code == 303
    assert cb.headers["location"] == "/account"
    assert client.cookies.get("gw2mcp_account_session")
    return cb


async def test_callback_establishes_session(client, pool):
    await _login(client)
    page = await client.get("/account")
    assert page.status_code == 200
    assert "p@example.com" in page.text
    assert "linked" in page.text  # tier
    assert "not stored" in page.text
    assert "same account you used" in page.text  # discord-unlinked hint
    assert resp_has_csrf(page.text)


def resp_has_csrf(text: str) -> bool:
    return "name='csrf'" in text


async def test_callback_without_nonce_cookie_400(client):
    """Login-CSRF: valid state/code from browser A fails in browser B."""
    resp = await client.get("/account", follow_redirects=False)
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    client.cookies.clear()
    with respx.mock:
        respx.post("https://api.workos.com/user_management/authenticate").mock(
            return_value=httpx.Response(200, json=AUTH_JSON)
        )
        cb = await client.get(f"/account/callback?state={state}&code=CODE")
    assert cb.status_code == 400


async def test_callback_expired_state_400(client):
    state = sign_token(SIGN_KEY, "account", {"nh": "x"}, now=0.0, ttl_s=1.0)
    resp = await client.get(f"/account/callback?state={state}&code=CODE")
    assert resp.status_code == 400


async def test_page_db_failure_503(client):
    await _login(client)  # server_deps.pool is None here → load fails closed
    page = await client.get("/account")
    assert page.status_code == 503


async def test_session_cookie_is_purpose_bound(client, pool):
    """A link state token pasted as a session cookie must not verify."""
    forged = sign_token(SIGN_KEY, "link", {"discord_id": "555", "name": "x"}, now=time.time(), ttl_s=600.0)
    client.cookies.set("gw2mcp_account_session", forged)
    resp = await client.get("/account", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)  # treated as signed-out
```

- [ ] **Step 4: Run tests to verify they fail**

Run: `uv run pytest tests/test_account_routes.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'gw2mcp.mcpserver.account_routes'`

- [ ] **Step 5: Create `src/gw2mcp/mcpserver/account_routes.py`**

```python
"""/account web page: browser-side GW2 API key management (spec 2026-07-25).

AuthKit login → signed session cookie → key form. The key never transits the
LLM: the agent only ever hands out the static /account URL (account_info
tool). All responses go through webutil for no-store/no-referrer/CSP; every
interpolated value is html.escape()d.
"""

from __future__ import annotations

import html
import logging
import time

from cryptography.fernet import Fernet
from starlette.requests import Request
from starlette.responses import Response

from gw2mcp.auth import persons
from gw2mcp.auth.linktoken import sign_token, verify_token
from gw2mcp.auth.workos_link import ExchangeError, authorize_url, exchange_code, link_configured
from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver import webutil
from gw2mcp.mcpserver.deps import DepsHolder

logger = logging.getLogger(__name__)

NONCE_COOKIE = "gw2mcp_account_nonce"
SESSION_COOKIE = "gw2mcp_account_session"
FLASH_COOKIE = "gw2mcp_account_flash"
FLASH_TTL_S = 60.0

_UNAVAILABLE = ("Service temporarily unavailable", "Please try again later.")
_EXPIRED = ("Session expired", "Open /account again to sign in.")


def account_configured(settings: Settings) -> bool:
    """False when the link flow isn't configured (no /account either). If the
    link flow IS configured but the Fernet key is missing/invalid, raise —
    never expose a login whose save step can only fail (fail-closed, same
    philosophy as build_auth)."""
    if not link_configured(settings):
        return False
    try:
        Fernet(settings.gw2_key_encryption_key.encode())
    except Exception as exc:
        raise ValueError(
            "Link settings are present but GW2_KEY_ENCRYPTION_KEY is missing or not "
            "valid Fernet material — refusing to expose /account."
        ) from exc
    return True


def _simple(title: str, body: str, status: int = 200) -> Response:
    return webutil.page(f"<h2>{html.escape(title)}</h2><p>{html.escape(body)}</p>", status)


def _session(request: Request, settings: Settings) -> dict | None:
    return verify_token(
        settings.link_signing_key,
        "account-session",
        request.cookies.get(SESSION_COOKIE, ""),
        now=time.time(),
    )


def _account_html(
    email: str, tier: str, key_stored: bool, discord_linked: bool, flash_msg: str | None, csrf: str
) -> str:
    parts = ["<h2>Your account</h2>"]
    if flash_msg:
        parts.append(f"<p><strong>{html.escape(flash_msg)}</strong></p>")
    parts.append(f"<p>Signed in as: <strong>{html.escape(email)}</strong></p>")
    parts.append(f"<p>Tier: {html.escape(tier)}</p>")
    if discord_linked:
        parts.append("<p>Discord: linked</p>")
    else:
        parts.append(
            "<p>Discord: not linked. Linked your Discord already? Make sure you signed in "
            "here with the same account you used for /link.</p>"
        )
    parts.append(f"<p>GW2 API key: {'&#10003; stored' if key_stored else 'not stored'}</p>")
    csrf_input = f"<input type='hidden' name='csrf' value='{html.escape(csrf)}'>"
    parts.append(
        "<form method='post' action='/account/key'>"
        f"{csrf_input}"
        "<label>New key: <input type='password' name='key' value='' autocomplete='off'></label> "
        "<button type='submit' name='action' value='save'>Save</button></form>"
    )
    parts.append(
        "<form method='post' action='/account/key'>"
        f"{csrf_input}"
        "<button type='submit' name='action' value='clear'>Clear stored key</button></form>"
    )
    return "".join(parts)


def register_account_routes(mcp, holder: DepsHolder) -> None:
    @mcp.custom_route("/account", methods=["GET"])
    async def account_page(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        sess = _session(request, s)
        if sess is None:
            nonce = webutil.new_nonce()
            state = sign_token(
                s.link_signing_key,
                "account",
                {"nh": webutil.nonce_hash(nonce)},
                now=time.time(),
                ttl_s=s.link_state_ttl_s,
            )
            resp = webutil.redirect(authorize_url(s, state, path="/account/callback"), 307)
            webutil.set_nonce_cookie(resp, NONCE_COOKIE, nonce, s, int(s.link_state_ttl_s))
            return resp
        try:
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_or_create_by_workos_id(pool, sess["workos_id"])
            key_stored = await persons.has_gw2_key(pool, person.person_id)
            discord_linked = await persons.has_discord_link(pool, person.person_id)
        except Exception:
            logger.exception("account page load failed")
            return _simple(*_UNAVAILABLE, 503)
        flash = verify_token(
            s.link_signing_key, "account-flash", request.cookies.get(FLASH_COOKIE, ""), now=time.time()
        )
        csrf = sign_token(
            s.link_signing_key,
            "account-csrf",
            {"jti": sess["jti"]},
            now=time.time(),
            ttl_s=s.account_session_ttl_s,
        )
        resp = webutil.page(
            _account_html(
                email=sess.get("email") or sess["workos_id"],
                tier=person.tier,
                key_stored=key_stored,
                discord_linked=discord_linked,
                flash_msg=flash.get("msg") if flash else None,
                csrf=csrf,
            )
        )
        if flash is not None:
            webutil.delete_cookie(resp, FLASH_COOKIE)
        return resp

    @mcp.custom_route("/account/callback", methods=["GET"])
    async def account_callback(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        data = verify_token(s.link_signing_key, "account", state, now=time.time())
        nonce = request.cookies.get(NONCE_COOKIE, "")
        if data is None or not code or not nonce or webutil.nonce_hash(nonce) != data.get("nh"):
            return _simple(*_EXPIRED, 400)
        try:
            user = await exchange_code(deps.http, s, code)
        except ExchangeError:
            logger.exception("workos code exchange failed")
            return _simple("Something went wrong", "Sign-in could not be completed.", 502)
        sess = sign_token(
            s.link_signing_key,
            "account-session",
            {"workos_id": user.id, "email": user.email or "", "jti": webutil.new_nonce()},
            now=time.time(),
            ttl_s=s.account_session_ttl_s,
        )
        resp = webutil.redirect("/account", 303)
        resp.set_cookie(
            SESSION_COOKIE,
            sess,
            max_age=int(s.account_session_ttl_s),
            httponly=True,
            secure=webutil.cookie_secure(s),
            samesite="lax",
            path="/",
        )
        webutil.delete_cookie(resp, NONCE_COOKIE)
        return resp
```

- [ ] **Step 6: Wire into `app.py`**

In `src/gw2mcp/mcpserver/app.py` add the import and registration:

```python
from gw2mcp.mcpserver.account_routes import account_configured, register_account_routes
```

and in `create_server`, after the `register_link_routes` block:

```python
    if account_configured(settings):
        register_account_routes(mcp, holder)
```

- [ ] **Step 7: Fix the `/link` test fixture for the new startup gate**

`tests/test_link_routes.py`'s `linked_settings` now trips `account_configured`'s ValueError (link configured, empty Fernet key). Add to that fixture:

```python
    from cryptography.fernet import Fernet

    settings.gw2_key_encryption_key = Fernet.generate_key().decode()
```

- [ ] **Step 8: Run the new tests, then the full suite**

Run: `uv run pytest tests/test_account_routes.py -v` then `uv run pytest -q`
Expected: PASS / all green.

- [ ] **Step 9: Commit**

```bash
git add -A src tests
git commit -m "feat: /account login flow — AuthKit + nonce-bound session"
```

---

### Task 6: `POST /account/key` — save/clear with tokeninfo validation

**Files:**
- Modify: `src/gw2mcp/mcpserver/account_routes.py` (add the route + helpers inside `register_account_routes`, constants at module level)
- Modify test: `tests/test_account_routes.py` (append)

**Interfaces:**
- Consumes: everything Task 5 produced; `encrypt_gw2_key` from `gw2mcp.auth.crypto`; `persons.set_gw2_key`.
- Produces: route `POST /account/key` (form fields `csrf`, `action` ∈ {`save`, `clear`}, `key`); module constants `TOKENINFO_URL = "https://api.guildwars2.com/v2/tokeninfo"` and `GW2_PERMISSIONS` (frozenset).

- [ ] **Step 1: Append the failing tests**

Append to `tests/test_account_routes.py`:

```python
import re


def _csrf_from(text: str) -> str:
    match = re.search(r"name='csrf' value='([^']+)'", text)
    assert match, text
    return match.group(1)


TOKENINFO = "https://api.guildwars2.com/v2/tokeninfo"
GOOD_KEY = "ABCD1234-0000-0000-0000-000000000000"
TOKENINFO_JSON = {"id": "x", "name": "my-mcp-key", "permissions": ["account", "wallet", "bogus"]}


async def _login_and_get_csrf(client, pool):
    await _login(client)
    page = await client.get("/account")
    return _csrf_from(page.text)


async def test_save_happy_path_prg_and_flash(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    with respx.mock:
        route = respx.get(TOKENINFO).mock(return_value=httpx.Response(200, json=TOKENINFO_JSON))
        resp = await client.post(
            "/account/key", data={"csrf": csrf, "action": "save", "key": GOOD_KEY},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/account"
    assert GOOD_KEY not in resp.text
    # key travelled in the Authorization header, not the URL
    sent = route.calls[0].request
    assert sent.headers["authorization"] == f"Bearer {GOOD_KEY}"
    assert "access_token" not in str(sent.url)
    assert pool.keys.get("k")  # ciphertext stored
    page = await client.get("/account")
    assert "my-mcp-key" in page.text
    assert "account, wallet" in page.text
    assert "bogus" not in page.text  # unknown permission dropped
    assert GOOD_KEY not in page.text
    again = await client.get("/account")
    assert "my-mcp-key" not in again.text  # flash consumed


async def test_save_rejected_key_400_nothing_stored(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    with respx.mock:
        respx.get(TOKENINFO).mock(return_value=httpx.Response(401, json={"text": "Invalid access token"}))
        resp = await client.post(
            "/account/key", data={"csrf": csrf, "action": "save", "key": "typo-key"}
        )
    assert resp.status_code == 400
    assert "rejected" in resp.text
    assert "typo-key" not in resp.text  # never echo the key
    assert not pool.keys.get("k")


async def test_save_tokeninfo_network_failure_503(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    with respx.mock:
        respx.get(TOKENINFO).mock(side_effect=httpx.ConnectError("down"))
        resp = await client.post(
            "/account/key", data={"csrf": csrf, "action": "save", "key": GOOD_KEY}
        )
    assert resp.status_code == 503
    assert not pool.keys.get("k")


async def test_clear_key(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    pool.keys["k"] = b"old-ciphertext"
    resp = await client.post(
        "/account/key", data={"csrf": csrf, "action": "clear"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert pool.keys["k"] is None


async def test_post_without_session_400(client, pool):
    resp = await client.post("/account/key", data={"csrf": "x", "action": "clear"})
    assert resp.status_code == 400


async def test_post_missing_csrf_403(client, pool):
    await _login_and_get_csrf(client, pool)
    resp = await client.post("/account/key", data={"action": "clear"})
    assert resp.status_code == 403


async def test_csrf_from_other_session_of_same_user_403(client, pool):
    """Session binding, not just user binding: a CSRF token minted for a
    different jti of the same WorkOS user must fail."""
    await _login_and_get_csrf(client, pool)
    foreign = sign_token(
        SIGN_KEY, "account-csrf", {"jti": "some-other-session"}, now=time.time(), ttl_s=1800.0
    )
    resp = await client.post("/account/key", data={"csrf": foreign, "action": "clear"})
    assert resp.status_code == 403


async def test_post_bad_origin_403(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    resp = await client.post(
        "/account/key",
        data={"csrf": csrf, "action": "clear"},
        headers={"origin": "https://evil.example.com"},
    )
    assert resp.status_code == 403


async def test_xss_key_name_rendered_inert(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    evil = {"id": "x", "name": "<script>alert(1)</script>", "permissions": ["account"]}
    with respx.mock:
        respx.get(TOKENINFO).mock(return_value=httpx.Response(200, json=evil))
        await client.post(
            "/account/key", data={"csrf": csrf, "action": "save", "key": GOOD_KEY},
            follow_redirects=False,
        )
    page = await client.get("/account")
    assert "<script>" not in page.text
    assert "&lt;script&gt;" in page.text
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_account_routes.py -v -k "save or clear or csrf or origin or xss or without_session"`
Expected: FAIL — 404 on `/account/key` (route doesn't exist yet).

- [ ] **Step 3: Implement the route**

In `src/gw2mcp/mcpserver/account_routes.py`, add module-level constants (near the cookie names):

```python
TOKENINFO_URL = "https://api.guildwars2.com/v2/tokeninfo"
GW2_PERMISSIONS = frozenset(
    {
        "account",
        "builds",
        "characters",
        "guilds",
        "inventories",
        "progression",
        "pvp",
        "wvw",
        "tradingpost",
        "unlocks",
        "wallet",
    }
)
```

add the crypto import:

```python
from gw2mcp.auth.crypto import encrypt_gw2_key
```

add a module-level helper (below `_session`):

```python
async def _tokeninfo(http, key: str) -> dict | None:
    """dict on a valid key, None on a rejected key; raises on transport
    errors or unexpected statuses. The key rides in the Authorization header
    only — never a query string (query strings land in access logs). Never
    log this request or its headers."""
    resp = await http.get(TOKENINFO_URL, headers={"Authorization": f"Bearer {key}"})
    if resp.status_code == 200:
        info = resp.json()
        return info if isinstance(info, dict) else None
    if resp.status_code in (400, 401, 403):
        return None
    raise RuntimeError(f"tokeninfo unexpected status {resp.status_code}")
```

and inside `register_account_routes`, after `account_callback`:

```python
    @mcp.custom_route("/account/key", methods=["POST"])
    async def account_key(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        if not webutil.origin_ok(request, s):
            return _simple("Request rejected", "Please reload /account and try again.", 403)
        sess = _session(request, s)
        if sess is None:
            return _simple(*_EXPIRED, 400)
        form = await request.form()
        csrf = verify_token(
            s.link_signing_key, "account-csrf", str(form.get("csrf", "")), now=time.time()
        )
        if csrf is None or csrf.get("jti") != sess["jti"]:
            return _simple("Request rejected", "Please reload /account and try again.", 403)
        try:
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_or_create_by_workos_id(pool, sess["workos_id"])
            if str(form.get("action", "save")) == "clear":
                await persons.set_gw2_key(pool, person.person_id, None)
                return _flash_redirect(s, "Stored key cleared.")
            key = str(form.get("key", "")).strip()
            if not key:
                return _simple("No key entered", "Enter a key, or use the Clear button.", 400)
            info = await _tokeninfo(deps.http, key)
            if info is None:
                return _simple(
                    "Key rejected",
                    "That key was rejected by the GW2 API — check for typos.",
                    400,
                )
            ciphertext = encrypt_gw2_key(s.gw2_key_encryption_key, key)
            await persons.set_gw2_key(pool, person.person_id, ciphertext)
            perms = sorted(GW2_PERMISSIONS.intersection(info.get("permissions", [])))
            name = str(info.get("name", ""))
            return _flash_redirect(
                s, f"Key '{name}' saved. Permissions: {', '.join(perms) or 'none'}."
            )
        except Exception:
            logger.exception("account key update failed")  # never logs the key or form
            return _simple(*_UNAVAILABLE, 503)
```

plus the flash helper (module level, below `_tokeninfo`):

```python
def _flash_redirect(settings: Settings, msg: str) -> Response:
    resp = webutil.redirect("/account", 303)
    flash = sign_token(
        settings.link_signing_key, "account-flash", {"msg": msg}, now=time.time(), ttl_s=FLASH_TTL_S
    )
    resp.set_cookie(
        FLASH_COOKIE,
        flash,
        max_age=int(FLASH_TTL_S),
        httponly=True,
        secure=webutil.cookie_secure(settings),
        samesite="lax",
        path="/",
    )
    return resp
```

- [ ] **Step 4: Run the account tests, then the full suite**

Run: `uv run pytest tests/test_account_routes.py -v` then `uv run pytest -q`
Expected: PASS / all green.

- [ ] **Step 5: Commit**

```bash
git add src/gw2mcp/mcpserver/account_routes.py tests/test_account_routes.py
git commit -m "feat: /account key save/clear with tokeninfo validation"
```

---

### Task 7: `account_info` tool + server instructions

**Files:**
- Modify: `src/gw2mcp/mcpserver/account_routes.py` (add `register_account_tool`)
- Modify: `src/gw2mcp/mcpserver/app.py` (register the tool unconditionally; extend `INSTRUCTIONS`)
- Modify test: `tests/test_account_routes.py` (append tool tests)

**Interfaces:**
- Consumes: `get_access_token` from `fastmcp.server.dependencies` (same pattern as `person_gate.py`), `persons.get_or_create_by_workos_id`/`has_gw2_key`/`has_discord_link`.
- Produces: MCP tool `account_info` (no parameters) returning a dict; `register_account_tool(mcp, holder)` called from `create_server` for every transport (the tool itself degrades without a token).

- [ ] **Step 1: Append the failing tests**

Append to `tests/test_account_routes.py`:

```python
from fastmcp import Client

from gw2mcp.mcpserver import account_routes


class FakeAccessToken:
    claims = {"sub": "user_01ABC"}


async def test_account_info_without_token(server_deps, account_settings):
    server_deps.settings = account_settings
    mcp = create_server(server_deps)
    async with Client(mcp) as c:
        result = await c.call_tool("account_info", {})
    data = result.data
    assert data["url"] == "https://gw2.example.com/account"
    assert "hosted" in data["note"]
    assert "gw2_key_stored" not in data or data.get("gw2_key_stored") is None


async def test_account_info_with_token(server_deps, account_settings, monkeypatch):
    server_deps.settings = account_settings
    pool = FakePersonsPool()
    server_deps.pool = pool
    monkeypatch.setattr(account_routes, "get_access_token", lambda: FakeAccessToken())
    mcp = create_server(server_deps)
    async with Client(mcp) as c:
        result = await c.call_tool("account_info", {})
    data = result.data
    assert data["url"] == "https://gw2.example.com/account"
    assert data["gw2_key_stored"] is False
    assert data["discord_linked"] is False
    assert data["tier"] == "linked"
    assert "same account you used for /link" in data["note"]


async def test_account_info_db_failure_fails_closed(server_deps, account_settings, monkeypatch):
    class BrokenPool:
        async def fetchrow(self, *a):
            raise ConnectionError("db down")

    server_deps.settings = account_settings
    server_deps.pool = BrokenPool()
    monkeypatch.setattr(account_routes, "get_access_token", lambda: FakeAccessToken())
    mcp = create_server(server_deps)
    async with Client(mcp) as c:
        with pytest.raises(Exception):
            await c.call_tool("account_info", {})
```

Note: if `test_person_gate.py` or `test_mcp_server.py` already fake the access token differently (check them), copy that established pattern instead.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_account_routes.py -v -k account_info`
Expected: FAIL — unknown tool `account_info`.

- [ ] **Step 3: Implement the tool**

In `src/gw2mcp/mcpserver/account_routes.py` add imports:

```python
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
```

and at module level (after `register_account_routes`):

```python
def register_account_tool(mcp, holder: DepsHolder) -> None:
    @mcp.tool
    async def account_info() -> dict:
        """Where and how to manage your GW2 API key for account-aware features.

        Returns the /account web page URL plus non-secret status (whether a
        key is stored, tier, Discord link). NEVER ask the user to paste an
        API key into the conversation — send them to the URL instead.
        """
        deps = await holder.get()
        s = deps.settings
        url = f"{s.public_base_url.rstrip('/')}/account" if s.public_base_url else None
        token = get_access_token()
        if token is None:
            return {
                "url": url,
                "note": (
                    "Account features require the hosted (HTTP + OAuth) server; "
                    "this local server has no per-user accounts."
                ),
            }
        try:
            sub = (token.claims or {}).get("sub")
            if not sub:
                raise ValueError("token missing sub")
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_or_create_by_workos_id(pool, sub)
            key_stored = await persons.has_gw2_key(pool, person.person_id)
            discord_linked = await persons.has_discord_link(pool, person.person_id)
        except Exception:
            logger.exception("account_info failed; failing closed")
            raise ToolError("Service temporarily unavailable — please try again later.") from None
        note = None
        if not discord_linked:
            note = (
                "If you already linked Discord, make sure you signed into /account "
                "with the same account you used for /link."
            )
        return {
            "url": url,
            "gw2_key_stored": key_stored,
            "discord_linked": discord_linked,
            "tier": person.tier,
            "note": note,
        }
```

- [ ] **Step 4: Wire into `app.py`**

Extend the import:

```python
from gw2mcp.mcpserver.account_routes import (
    account_configured,
    register_account_routes,
    register_account_tool,
)
```

In `create_server`, after `register_gw2api_tools(mcp, holder)`:

```python
    register_account_tool(mcp, holder)
```

And append one sentence to `INSTRUCTIONS`:

```python
    " Users can store a GW2 API key for future account-aware features via the "
    "/account web page — call account_info for the URL and current status; never "
    "ask users to paste API keys into the chat."
)
```

(i.e. the string join gains that final segment before the closing paren.)

- [ ] **Step 5: Run the tool tests, then the full suite**

Run: `uv run pytest tests/test_account_routes.py -v` then `uv run pytest -q`
Expected: PASS / all green. `test_mcp_server.py` may assert on the tool list — if it enumerates tools, add `account_info`.

- [ ] **Step 6: Commit**

```bash
git add -A src tests
git commit -m "feat: account_info tool + /account server instructions"
```

---

### Task 8: Docs — README auth section + WorkOS checklist

**Files:**
- Modify: `README.md`

No tests; verify by reading.

- [ ] **Step 1: Update the WorkOS dashboard checklist**

Find the redirect-URI checklist in `README.md` (grep for `link/callback`). Alongside the existing `/link/callback` entry, add:

```markdown
- Add `{PUBLIC_BASE_URL}/account/callback` to the allowed Redirect URIs
  (exact byte match — `127.0.0.1` vs `localhost` matters).
```

- [ ] **Step 2: Document `/account` in the auth section**

In the README auth section, after the `/link`//`/setkey` description, add:

```markdown
### /account — GW2 API key for MCP clients

MCP users (Claude Desktop etc.) manage their GW2 API key in the browser at
`{PUBLIC_BASE_URL}/account` — sign in with the same WorkOS account the MCP
OAuth uses, then save/replace/clear the key. Keys are validated against the
GW2 API before storing and encrypted at rest; the key never appears in the
agent conversation. The `account_info` MCP tool returns this URL plus
non-secret status (key stored, tier, Discord linked).

The key is stored on the person, not the surface: set it via Discord
`/setkey` or via `/account` and it is available to both — provided you sign
into the same WorkOS account in both places. `/link` now asks for an explicit
confirmation in the browser before attaching a Discord account.

New env var: `ACCOUNT_SESSION_TTL_S` (optional, default 1800) — browser
session lifetime for /account.
```

Adjust wording/placement to match the README's existing voice — the facts above are the requirement.

- [ ] **Step 3: Full suite + commit**

Run: `uv run pytest -q` (unchanged code, but confirm green before the final commit)

```bash
git add README.md
git commit -m "docs: /account page + WorkOS redirect URI checklist entry"
```

---

## Post-plan verification (manual, user-run)

Not part of the automated tasks — remind the user at the end:

1. Add `{PUBLIC_BASE_URL}/account/callback` to WorkOS allowed Redirect URIs (dashboard), matching the host byte-for-byte (`127.0.0.1`, not `localhost`).
2. Ensure `GW2_KEY_ENCRYPTION_KEY` in `.env` is valid Fernet material (server now refuses to start otherwise when link settings are present).
3. Restart `gw2mcp-server --transport http` (the user runs the server — do not start it) and smoke-test: `/account` in a browser → AuthKit login → save a real key → Discord `/whoami` shows "key stored"; `/link` now shows a confirmation page before linking.
