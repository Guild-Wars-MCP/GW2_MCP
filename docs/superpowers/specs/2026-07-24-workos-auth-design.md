# WorkOS Authentication & Unified Identity — Design

**Date:** 2026-07-24
**Status:** Approved (brainstorm complete, pending implementation plan)

## Goal

One person = one account across both surfaces (Discord bot, remote MCP). The
unified identity controls per-person quotas/budget, access tiers,
personalization (GW2 API key, preferences), and usage attribution.

## Decisions

- **WorkOS AuthKit is authentication only.** Supabase Postgres remains the
  system of record for persons, identities, tiers, and personalization
  (Approach A; "everything in WorkOS" was rejected because gating is already
  an SQL aggregate over `run_traces`, and a GW2 API key must not live in IdP
  metadata).
- **Remote (HTTP) MCP requires OAuth.** No anonymous remote access. stdio and
  in-memory transports stay unauthenticated.
- **Discord works unlinked** at today's experience (existing anonymous
  rate limits, no personalization). Linking is an upgrade, never a wall.
- **Open signup** via AuthKit into a default `linked` tier; tier upgrades are
  manual (`UPDATE persons SET tier = ...`).
- **Upgrade path to sign-in-with-Discord through WorkOS** (Approach C) is
  kept open by the data model but not built now.

## Architecture

```
                 ┌─────────────── WorkOS AuthKit ───────────────┐
                 │   login/signup · OAuth 2.1 AS · JWKS · DCR   │
                 └───────┬──────────────────────────┬───────────┘
                         │ JWT (Bearer)             │ redirect flow
                         ▼                          ▼
  ChatGPT/Claude ─► MCP HTTP transport      /link/start · /link/callback
                    (AuthKitProvider)       (custom routes, same app)
                         │                          │
                         ▼                          ▼
                 ┌──────────── Supabase Postgres ────────────┐
                 │  persons · identities · run_traces        │
                 └───────────────────▲───────────────────────┘
                                     │ identity resolution + gating
  Discord user ──► /ask ── discord_bot adapter ── AdmissionGate
```

- FastMCP's built-in `AuthKitProvider` validates WorkOS JWTs locally
  (JWKS-cached; no WorkOS API call per request) and serves the RFC 9728
  Protected Resource Metadata that lets MCP clients discover the flow.
  Dynamic Client Registration must be enabled in the WorkOS dashboard.
- The Discord adapter resolves `discord_user_id → person_id` (or anonymous)
  before the admission gate; the gate applies tier limits or anonymous limits.
- The link flow is two custom routes mounted on the existing FastMCP HTTP
  app — no new service or deployment.

## Data model

**`persons`** — the canonical human.

| column | type | notes |
|---|---|---|
| `person_id` | uuid pk | |
| `workos_user_id` | text unique not null | JWT `sub` |
| `tier` | text not null default `'linked'` | |
| `gw2_api_key_ciphertext` | bytea null | Fernet-encrypted app-side |
| `prefs` | jsonb default `'{}'` | |
| `created_at` | timestamptz | |

**`identities`** — external IDs resolving to a person.

| column | type | notes |
|---|---|---|
| `provider` | text | only `'discord'` for now |
| `external_id` | text | Discord snowflake |
| `person_id` | uuid fk | |
| `linked_at` | timestamptz | |

Unique on `(provider, external_id)` **and** `(provider, person_id)`: one
Discord account per person, one person per Discord account.

**`run_traces`** — add nullable `person_id`. Unlinked/pre-auth traces keep
null. Sequence this migration with the still-unapplied provider-column
migration.

**Tiers** are text values with limits defined in `settings.py` (existing
pattern): `anonymous` (implicit — no person row; today's limits), `linked`
(default on signup), `trusted`, `admin`. Tiers never bypass the global
budget kill-switch.

**GW2 API key**: encrypted app-side with Fernet using `GW2MCP_ENCRYPTION_KEY`
before touching Postgres; never in traces or logs. Storage groundwork only —
no tools consume it yet; account-aware tools are a separate future project.

## Discord link flow

Slash commands (all replies ephemeral):

- **`/link`** — reply with a button to
  `https://<public-host>/link/start?state=<token>`. State token is
  HMAC-signed (`GW2MCP_LINK_SIGNING_KEY`), payload `{discord_user_id, exp}`,
  TTL ~10 minutes. Ephemerality is what makes the link trustworthy: only the
  account owner sees the URL. Already-linked `/link` says so and points at
  `/unlink` — no silent re-linking, no merge logic.
- **`/whoami`** — link status, tier, whether a GW2 key is stored.
- **`/unlink`** — deletes the identity row; person row and history remain.
- **`/setkey`** — Discord modal (input never lands in channel history);
  encrypt and store. Empty input clears the key.

Web routes (custom routes on the FastMCP HTTP app):

- **`/link/start`** — verify state token, redirect to the AuthKit authorize
  URL, threading the signed token through OAuth's own `state` parameter (one
  mechanism serves as both CSRF protection and the Discord-snowflake carrier;
  no server-side session storage).
- **`/link/callback`** — exchange the code via the WorkOS SDK; in one
  transaction: get-or-create `persons` (tier `linked`), upsert `identities`.
  Render a plain "Linked! You can close this tab" page.

## MCP request path

`AuthKitProvider` rejects missing/invalid tokens before tool code runs. A
small resolver takes the token's `sub` and get-or-creates the `persons` row —
first contact can be either surface; the row is the same. MCP tool calls get
per-person, per-tier rate limits (numbers in `settings.py`) enforced with the
same aggregate-query style as the Discord gate. No LLM budget involvement —
MCP callers bring their own model.

## Gating changes

`AdmissionGate.check()` gains a resolution step:
`discord_user_id → (person_id, tier) | anonymous`.

- **Linked**: per-person limit for the tier, aggregated over
  `run_traces.person_id`. Guild limit and the global $50/month kill-switch
  still apply.
- **Unlinked**: exactly today's behavior (user_id + guild limits).
- The one-aggregate-query / no-counters-table pattern is preserved; identity
  resolution joins into the same round-trip.

## Error handling

Fail-closed, with one deliberate asymmetry:

- **MCP**: JWKS unreachable or token invalid → deny. No degraded anonymous
  mode.
- **Discord identity resolution DB error** → deny (existing `UNAVAILABLE`
  verdict). Not "fall back to anonymous": the same outage that broke
  resolution also broke the budget query, so the degraded path would spend
  money unmetered.
- **Link callback errors** (expired state, exchange failure) → friendly error
  page, no partial writes (single transaction), user retries `/link`.
- **Decryption failure** on a stored GW2 key → treat as no key stored, log
  loudly, never crash the request.

## Testing

- **Unit**: state-token sign/verify/expiry; encryption round-trip; resolver
  get-or-create idempotency; gate verdicts per tier (table-driven, like
  existing gating tests).
- **Integration**: link callback with mocked WorkOS SDK (success, expired
  state, duplicate link); MCP path with a stubbed token verifier.
- **Manual smoke** (user-run): WorkOS staging env + Claude Desktop remote
  MCP connect end-to-end; real `/link` from Discord.

## New configuration (settings.py pattern)

`WORKOS_API_KEY`, `WORKOS_CLIENT_ID`, `AUTHKIT_DOMAIN`,
`GW2MCP_PUBLIC_BASE_URL`, `GW2MCP_LINK_SIGNING_KEY`,
`GW2MCP_ENCRYPTION_KEY`, per-tier limit numbers. Auth is disabled by default
for stdio and the in-memory test path.

## Out of scope

- Account-aware MCP/agent tools that consume the stored GW2 API key.
- Sign-in-with-Discord through WorkOS (Approach C) — data model supports it.
- Account merge logic; any admin UI for tiers.
- Anonymous access to the remote MCP endpoint.

## Implementation notes / risks

- Verify the installed `fastmcp` version ships `AuthKitProvider` (and its
  exact import path) before planning around it.
- Enabling DCR in WorkOS is a dashboard step easy to forget; without it,
  Claude/ChatGPT cannot self-register as OAuth clients.
- `GW2MCP_PUBLIC_BASE_URL` must be a stable HTTPS origin for both the OAuth
  resource metadata and the link callback registered with WorkOS.
