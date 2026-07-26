# /account page — GW2 API key entry for MCP users

Date: 2026-07-25
Status: approved

## Goal

MCP users (Claude Desktop and other OAuth'd HTTP MCP clients) can store, replace,
and clear their encrypted GW2 API key — the MCP-side equivalent of Discord's
`/setkey` — via a browser page on the FastMCP HTTP app. The key never transits
the LLM: nothing secret ever appears in the agent conversation, only a static
URL.

## Decisions (settled during brainstorming)

1. **Page auth: WorkOS AuthKit browser login.** `GET /account` redirects to the
   same AuthKit the MCP OAuth uses; the callback sets a short-lived signed
   session cookie. No capability-bearing URLs ever appear in chat logs.
   (Rejected: signed-URL tool — puts a live write capability in the LLM
   transcript; key-via-tool-param — key would transit the LLM.)
2. **Page scope: key form + status.** Set/replace/clear key, plus a status
   readout: tier, Discord linked yes/no, key stored yes/no (never the key
   itself). Browser equivalent of Discord `/whoami`.
3. **Discovery: `account_info` MCP tool** returning `{url, gw2_key_stored,
   tier}` for the authenticated caller, plus a sentence in the server
   `INSTRUCTIONS` pointing at `/account`.
4. **Validation: validate on save.** Submitted keys are checked against GW2
   `/v2/tokeninfo` before storing; invalid keys are rejected with a clear
   message and nothing is stored. On success the page shows the key's name and
   permission scopes.

## Key sharing across surfaces

The key is stored on the **person** (`persons.gw2_api_key_ciphertext`), not the
surface. Discord `/setkey` requires `/link` first, so every Discord-stored key
belongs to a WorkOS-backed person; the MCP OAuth token's `sub` resolves to the
same person row via `get_or_create_by_workos_id`. Set the key on either
surface and it is available on both — **provided the user signs into the same
WorkOS account in both places.** Different accounts → two person rows → two
independent keys.

Mitigation for that mismatch: when `/account` shows no Discord link, the page
includes a hint — "Linked your Discord already? Make sure you signed in here
with the same account you used for `/link`." `account_info` includes
`discord_linked` so the agent can give the same explanation.

## Architecture

Three browser routes in a new `mcpserver/account_routes.py`, mirroring the
structure and error style of `link_routes.py`, registered from `app.py` under
the same `link_configured(settings)` gate (it already checks every setting this
flow needs: `public_base_url`, `link_signing_key`, `workos_client_id`,
`workos_api_key`).

### `GET /account`

- No valid session cookie → redirect to AuthKit (`authorize_url`) with a signed
  state token: purpose `account`, ~10 min TTL, redirect URI
  `{public_base_url}/account/callback`.
- Valid cookie → render the account page:

```
── Your account ───────────
 Tier: free
 Discord: linked            (or: not linked, + mismatch hint)
 GW2 API key: ✓ stored      (or: not stored)

 [ new key: ________ ] [Save]
 [Clear stored key]
```

### `GET /account/callback`

Verify state (purpose `account`), `exchange_code` (existing helper in
`workos_link.py`), `get_or_create_by_workos_id`, set session cookie, redirect
to `/account`. Exchange or DB failure → generic error page, nothing stored
(fail closed, same as `link_routes`).

### `POST /account/key`

Requires a valid session cookie; otherwise re-render the signed-out state.

- **Save** (non-empty key): `GET https://api.guildwars2.com/v2/tokeninfo` with
  the submitted key (via `deps.http`). Invalid/401 → re-render with "That key
  was rejected by the GW2 API — check for typos", nothing stored. Valid →
  `encrypt_gw2_key` + `persons.set_gw2_key`, re-render showing the key's name
  and permissions. Tokeninfo network failure → generic error, nothing stored.
- **Clear** (explicit button, separate form action): `set_gw2_key(pool,
  person_id, None)`, re-render.

### Session cookie

Same HMAC-token format as `linktoken` (base64url payload + HMAC-SHA256, signed
with `link_signing_key`), carrying the WorkOS user id, purpose
`account-session`, ~30 min TTL. Set with `HttpOnly; Secure; SameSite=Lax`.
`SameSite=Lax` is the CSRF protection: cross-site form POSTs do not carry the
cookie, so no separate CSRF token is needed.

### Token purpose field (security prerequisite)

`linktoken.py` tokens currently have no purpose field. Reusing the same signing
key and format for account sessions would allow token confusion: a `/link`
state token (carrying a Discord snowflake) would verify as an account cookie
and its snowflake would be read as a WorkOS user id. Fix: add a `purpose`
string inside the signed payload (`link`, `account`, `account-session`),
required and checked on verify. Existing `/link` call sites
(`discord_bot.py`, `link_routes.py`) pass `purpose="link"`. Tokens of
different purposes are non-interchangeable.

### `account_info` tool

Read-only MCP tool. With an access token (HTTP transport): resolve `sub` →
person, return `{url, gw2_key_stored, discord_linked, tier}` — never the key
itself. Without a token (stdio/in-memory): return `{url}` plus a note that
account features require the hosted server. Needs one new query helper in
`persons.py`: `has_discord_link(pool, person_id) -> bool`.

## Error handling

Same philosophy as the rest of the auth surface: fail closed, generic
user-facing pages, details only in server logs. Expired/invalid state or
cookie → friendly "session expired, reload /account" page, never a stack
trace. DB unavailable → "service temporarily unavailable".

## Operational changes

- WorkOS dashboard: add `{public_base_url}/account/callback` to the allowed
  redirect URIs (documented alongside the existing `/link/callback` checklist).
- README auth section: describe `/account`, key sharing across surfaces, and
  the same-WorkOS-account requirement.

## Testing

Follow existing patterns:

- **linktoken purpose** (unit): tokens with mismatched purpose fail to verify;
  legacy behavior preserved for `purpose="link"` round-trips.
- **Routes** (ASGI test client + respx): signed-out redirect to AuthKit;
  callback happy path sets cookie; state/cookie expiry; tokeninfo 200/401 and
  network failure on save; clear; DB failure fails closed.
- **Tool**: `account_info` with and without an access token.

## Out of scope

- Backporting tokeninfo validation to Discord `/setkey`.
- Any tools that *consume* the stored key (account-aware tools are a separate
  future project).
- Person-merge for users who accidentally created two WorkOS accounts.
