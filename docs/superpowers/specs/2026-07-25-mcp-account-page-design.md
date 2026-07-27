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

## /link confirmation (prerequisite)

Security review found that shipping shared-person key management while the
existing `/link` flow allows unconfirmed identity attachment is not a coherent
boundary: an attacker who runs `/link` and hands the victim the resulting URL
gets their Discord identity attached to the victim's person the moment the
victim signs in — after which Discord `/setkey` reaches the victim's stored
key. The confused-deputy is the Discord id *inside* the state token, so
browser binding alone cannot fix it; the missing control is confirmation of
the identity being linked. This spec therefore repairs `/link` first.

Changes to the existing flow:

- **Bot (`/link` command):** the signed state (purpose `link`) now carries the
  Discord display name alongside the snowflake (`interaction.user` is in
  hand), so the confirmation page can show a recognizable identity.
- **`GET /link/start`:** verifies the bot-minted state as today, then sets a
  ~10 min nonce cookie and re-signs an augmented state (snowflake, display
  name, `sha256(nonce)`, fresh expiry) for the OAuth round-trip — same
  browser-binding pattern as `/account`.
- **`GET /link/callback`:** verifies state + nonce cookie, exchanges the code
  — but **no longer writes**. It renders a confirmation page: "Link Discord
  account **@name** (`snowflake`) to **you@example.com**? [Confirm]". The form
  carries a signed token (purpose `link-confirm`, ~10 min TTL) holding the
  snowflake, the WorkOS user id from the exchange, and the nonce hash — the
  exchange is not repeated later.
- **`POST /link/confirm`** (new): verifies the confirm token, nonce cookie,
  and `Origin`; deletes the nonce cookie; runs the existing `link_discord`
  transaction; renders the existing outcome pages.

A victim opening an attacker's URL now sees the attacker's Discord name on the
confirmation page and can decline. A supplemental verification round-trip back
in Discord was considered and rejected: the confirmation page already puts
both identities in front of the person who owns the WorkOS account, and the
extra friction buys little.

## Architecture

Three browser routes in a new `mcpserver/account_routes.py`, mirroring the
structure and error style of `link_routes.py`, registered from `app.py` under a
new `account_configured(settings)` gate: `link_configured(settings)` **plus** a
valid `gw2_key_encryption_key`, checked by constructing `Fernet(key)` at
registration time. If the link settings are present but the Fernet key is
missing/invalid, **startup fails loudly** (same philosophy as `build_auth`'s
RuntimeError) — never expose a login that can only fail at first save.

### `GET /account`

- No valid session cookie → generate a random login nonce; set it as a
  short-lived (~10 min) `HttpOnly; Secure; SameSite=Lax` **nonce cookie**, and
  redirect to AuthKit (`authorize_url`) with a signed state token: purpose
  `account`, ~10 min TTL, carrying `sha256(nonce)`; redirect URI
  `{public_base_url}/account/callback`. The nonce binds the flow to the
  initiating browser — a valid state/code pair pasted into another browser is
  useless without it (blocks login-CSRF / session fixation: attacker starts a
  login, captures the callback URL, sends it to a victim whose browser would
  otherwise get an attacker-account session and store the victim's key on the
  attacker's person row).
- Valid cookie → render the account page, including the **signed-in WorkOS
  email** so the user can recognize which account they're operating on:

```
── Your account ───────────
 Signed in as: you@example.com
 Tier: free
 Discord: linked            (or: not linked, + mismatch hint)
 GW2 API key: ✓ stored      (or: not stored)

 [ new key: ________ ] [Save]
 [Clear stored key]
```

### `GET /account/callback`

Verify state (purpose `account`) **and** that the nonce cookie is present and
its hash matches the one inside the signed state; delete the nonce cookie
(one-shot). Then `exchange_code` (existing helper in `workos_link.py`),
`get_or_create_by_workos_id`, set session cookie (carrying the WorkOS user id
and email), redirect to `/account`. Missing/mismatched nonce, exchange
failure, or DB failure → generic error page, nothing stored (fail closed, same
as `link_routes`).

Deliberate tradeoffs: no server-side single-use state store — the auth surface
stays stateless (linktoken's existing design); nonce-cookie deletion
approximates single-use, and residual replay is limited to the same browser
within the ~10 min TTL. PKCE is omitted: it binds the code to the
authorization *request*, not the browser, so it does not address this threat
for a confidential client holding a client secret.

### `POST /account/key`

Requires a valid session cookie, a valid CSRF form token, and (when the
browser sends one) an `Origin` header matching `public_base_url`; otherwise
re-render the signed-out state / a generic error.

- **Save** (non-empty key): `GET https://api.guildwars2.com/v2/tokeninfo` via
  `deps.http` with the submitted key in an **`Authorization: Bearer` header —
  never a query parameter** (query strings land in access logs and tracing).
  The request's headers and the form body must never be logged. Invalid/401 →
  re-render with "That key was rejected by the GW2 API — check for typos",
  nothing stored, key input empty. Valid → `encrypt_gw2_key` +
  `persons.set_gw2_key`, then redirect to `GET /account` (POST/Redirect/GET —
  see Response hygiene); the success message with the key's name and
  permissions travels in a short-lived signed flash cookie consumed on the
  next render, never in query parameters. Tokeninfo network failure → generic
  error, nothing stored.
- **Clear** (explicit button, separate form action): `set_gw2_key(pool,
  person_id, None)`, then redirect to `GET /account`.

### Session cookie & CSRF

Same HMAC-token format as `linktoken` (base64url payload + HMAC-SHA256, signed
with `link_signing_key`), carrying the WorkOS user id, email, and a **random
session id (`jti`)**, purpose `account-session`, ~30 min TTL. Set with
`HttpOnly; Secure; SameSite=Lax`.

CSRF is layered — `SameSite=Lax` alone is a site boundary, not an origin
boundary, and this endpoint replaces/deletes a stored credential:

1. `SameSite=Lax` cookie (cross-site form POSTs don't carry the session);
2. a signed CSRF token (purpose `account-csrf`, same TTL) that **copies the
   session's `jti`** — bound to this particular session, not merely to the
   WorkOS user — embedded in each rendered form and verified on POST;
3. `Origin` header, when present, must match `public_base_url`.

### Response hygiene (secret retention)

All `/account` and `/link` HTML responses carry `Cache-Control: no-store` and
`Referrer-Policy: same-origin` (not `no-referrer`: browsers derive the `Origin`
header through the referrer policy, so `no-referrer` degrades same-origin form
POSTs to `Origin: null` and the Origin CSRF layer would reject our own form;
`same-origin` still sends no referrer to external hosts). The submitted key is
never echoed into HTML —
not on success, not in error messages; the key input renders empty on
validation failure. After a successful save or clear, the response is a
redirect back to `GET /account` (POST/Redirect/GET), so refresh and history
restoration cannot resubmit the key.

### Output encoding (XSS)

All values interpolated into HTML are escaped with `html.escape` — in
particular the key name returned by `/v2/tokeninfo`, which is
attacker-influencable (a key handed to a victim can carry a malicious name)
and must be treated as untrusted. Permissions render only from the known GW2
permission-name set (unknown values are dropped or shown escaped). Responses
carry a restrictive CSP header (`default-src 'none'; style-src
'unsafe-inline'`) as a second layer. No template engine — the pages stay
hand-built like `link_routes`, with escaping at every interpolation point.

### Token purpose field (security prerequisite)

`linktoken.py` tokens currently have no purpose field. Reusing the same signing
key and format for account sessions would allow token confusion: a `/link`
state token (carrying a Discord snowflake) would verify as an account cookie
and its snowflake would be read as a WorkOS user id. Fix: add a `purpose`
string inside the signed payload (`link`, `link-confirm`, `account`,
`account-session`, `account-csrf`),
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
- **Adversarial**:
  - a valid state/code callback minted in "browser A" fails when redeemed
    without browser A's nonce cookie (the login-CSRF attack);
  - POST with a valid session but missing/wrong CSRF token fails; a CSRF token
    minted for a *different session of the same WorkOS user* (different `jti`)
    fails — proves session binding, not just user binding; mismatched `Origin`
    fails;
  - a tokeninfo response whose key name contains `<script>…` renders escaped,
    byte-for-byte inert;
  - startup raises when link settings are present but `gw2_key_encryption_key`
    is missing or not valid Fernet material.
- **/link confirmation**: callback renders the confirm page (with the state's
  Discord name and the exchanged email) and writes nothing; `link_discord`
  runs only on a valid `POST /link/confirm`; confirm token/nonce/`Origin`
  failures write nothing; a confirm token replayed after the nonce cookie is
  gone fails.
- **Response hygiene**: account responses carry `Cache-Control: no-store` and
  `Referrer-Policy: same-origin`; successful save/clear returns a redirect;
  the submitted key never appears in any response body.
- **Tool**: `account_info` with and without an access token.

## Out of scope

- Backporting tokeninfo validation to Discord `/setkey`.
- Any tools that *consume* the stored key (account-aware tools are a separate
  future project).
- Person-merge for users who accidentally created two WorkOS accounts.

(The `/link` confused-deputy gap, previously listed here as a follow-up, is
now in scope — see "/link confirmation (prerequisite)". Security review
correctly held that shared-person key management cannot ship while an
acknowledged alternate attachment route to the same record stays open.)
