# GW2 Authenticated Account API Tools — Design

**Date:** 2026-07-27
**Status:** Approved (brainstorming session)

## Goal

Let the agent answer questions with the user's own account context — "which
materials do I already have for crafting X?", "which dyes am I missing?",
"did I clear this week's raids?" — by adding authenticated GW2 API (`/v2`)
tools to the MCP server. Broad, thin coverage of the authenticated endpoints,
grouped into a small number of tools; no crafting-specific math layer in v1
(the agent composes public item/recipe tools with the new account tools).

## What already exists (built on, not rebuilt)

- `/account` page stores a Fernet-encrypted GW2 API key per person
  (`persons.gw2_api_key_ciphertext`), validated against `/v2/tokeninfo` on
  save. Discord `/setkey` also stores keys. `decrypt_gw2_key` exists in
  `auth/crypto.py`.
- `account_info` MCP tool resolves the caller via OAuth access token
  (WorkOS `sub` → person) and reports non-secret status.
- Anonymous GW2 API client (`mcpserver/gw2api_client.py`) with build-id-keyed
  static caching, plus public tools (`gw2api_tools.py`).
- Discord bot resolves Discord user → person itself and passes
  `UserContext(user_id, guild_id, person_id)` into `AgentCore`. Its MCP
  transport is in-memory (`MCP_SERVER_URL` unset; README states HTTP to the
  OAuth server is unsupported from the bot).

## Architecture

Two new modules mirroring the existing anonymous split:

- **`mcpserver/gw2account_client.py`** — authenticated calls. Each request
  takes a decrypted key (`Authorization: Bearer <key>`), uses the shared
  `httpx` client, and caches responses for ~60 s keyed
  `(person_id, path, params)`. Account caches are never shared across
  persons. Static lookups (items, currencies, recipes) reuse the existing
  build-id-keyed cache. Bulk ID resolution is chunked at the API limit of
  200 ids per request.
- **`mcpserver/gw2account_tools.py`** — grouped MCP tools, registered from
  `app.py` like `register_gw2api_tools`.

### Identity resolution

One helper used by every account tool, in priority order:

1. **OAuth path** (hosted HTTP MCP clients, e.g. Claude):
   `get_access_token()` → WorkOS `sub` → person — the existing
   `account_info` mechanism.
2. **Trusted in-process path** (Discord bot, REPL): a
   `contextvars.ContextVar[str | None]` holding `person_id`, set by the
   agent's tool executor around each `call_tool` from the `UserContext` it
   already carries. Same-process only, so neither the LLM nor any remote
   caller can spoof it; concurrent `/ask` runs are isolated per asyncio
   task.
3. Neither present → the tool returns the existing "hosted server required"
   guidance (matches `account_info` today). HTTP-connected agents without
   OAuth were already unsupported; no regression.

The key is decrypted only inside the tool call, used for the upstream
request, and never appears in tool output or LLM context. `person_id` is
likewise never an LLM-visible tool argument.

## Tool surface

| Tool | Params | Endpoints | GW2 key scope |
|---|---|---|---|
| `my_account` | `section: overview \| wallet` | `/v2/account`, `/v2/account/wallet` (currency IDs resolved to names) | `account`, `wallet` |
| `my_storage` | `section: bank \| materials \| shared`; `name_filter?: str` | `/v2/account/bank`, `/v2/account/materials`, `/v2/account/inventory` | `inventories` |
| `my_characters` | `name?: str`; `section: list \| overview \| inventory \| equipment \| crafting` | `/v2/characters`, `/v2/characters/:name/*` | `characters` (+ `inventories` for inventory) |
| `my_unlocks` | `kind: recipes \| dyes \| skins \| minis \| outfits \| gliders \| mounts \| home_nodes`; `name_filter?: str`; `check_ids?: list[int]` | `/v2/account/{recipes,dyes,skins,minis,outfits,gliders,mounts/types,home/nodes}` | `unlocks` |
| `my_progress` | `kind: achievements \| masteries \| raids \| dungeons \| worldbosses \| mapchests \| wizards_vault`; `achievement_ids?: list[int]` | `/v2/account/achievements`, `/v2/account/masteries`, `/v2/account/raids`, `/v2/account/dungeons`, `/v2/account/worldbosses`, `/v2/account/mapchests`, `/v2/account/wizardsvault/*` | `progression` |

Response-shaping rules (token budget, per the `demote_tables` lesson):

- **Storage/inventory:** drop empty slots, aggregate duplicate stacks,
  resolve item IDs → names server-side, filter by `name_filter` substring
  when given. Without a filter, cap output and append a "narrow with
  name_filter" note.
- **Unlocks:** without `check_ids` or `name_filter`, return counts only
  (skins/recipes number in the thousands). `check_ids` answers membership
  (`unlocked: true/false` per ID) for "can I craft/do I own X?" questions —
  the agent gets IDs from public search tools first.
- **Characters:** `section=list` ignores `name`; every other section
  requires `name` (structured error naming the available characters if the
  name doesn't match).
- **Achievements:** `achievement_ids` is required for `kind=achievements`
  (the full account list is thousands of entries); the agent finds IDs via
  existing wiki/public tools. Small kinds (raids, dungeons, masteries,
  worldbosses, mapchests, wizards_vault) return whole.

### `account_info` extension

`account_info` additionally reports the stored key's permission scopes via a
live `/v2/tokeninfo` call, so the agent can explain up front why a domain is
unavailable. No database schema change in v1.

### Known API limitation (explicit)

The GW2 API does **not** expose per-map or world-completion percentages.
"Completion" questions are answered via achievements, worldbosses,
mapchests, and masteries. Do not design against a phantom completion
endpoint.

## Data flow example

Discord: "what do I need to craft Bolt of Damask?" → gate admits → executor
sets `person_id` contextvar → agent: `search_items` (public) →
`my_unlocks(kind=recipes, check_ids=[recipe_id])` →
`my_storage(section=materials, name_filter=...)` /
`my_storage(section=bank, ...)` → agent computes have/need → ephemeral
answer. No bot changes beyond the executor contextvar.

## Error handling (fail closed, actionable, never fabricate)

| State | Behavior |
|---|---|
| No identity (HTTP client, no OAuth) | Existing "hosted server required" note |
| Person known, no key stored | Normal result: `{"gw2_key_stored": false, "action": "store a key at <public_base_url>/account"}` — agent relays instructions |
| Decrypt failure | Treated as absent (existing `decrypt_gw2_key` behavior), logged |
| GW2 401 (invalid/revoked key) | "Your key no longer works — re-save at /account" |
| GW2 403 (missing permission) | Names the missing scope: "your key lacks `inventories`; save a key with that permission" |
| GW2 5xx / timeout | `ToolError` "GW2 API unavailable — try again later" |

Rate budget: GW2 allows ~300 req/min; 60 s account caching plus 200-id
chunking keeps usage far below it.

## Privacy

Account-derived data flows only into the requesting user's ephemeral `/ask`
responses. Any future "post publicly / share answer" feature must exclude
answers containing account-derived data.

## Testing

pytest with mocked GW2 HTTP responses, following existing test patterns:

- Identity resolution: OAuth path, contextvar path, neither; two concurrent
  contextvar identities stay isolated.
- Each error-mapping row above (no key, 401, 403-with-scope, 5xx).
- Storage shaping: empty-slot dropping, stack aggregation, name resolution,
  `name_filter`, output cap note.
- `check_ids` membership answers; unlocks counts-only default.
- Cache isolation between two persons; 60 s TTL expiry.
- Manual: REPL smoke test with a real key, then Discord smoke test.

## Out of scope (later slices)

- Crafting tree math (recursive recipe expansion with have/need rollup) as a
  dedicated tool.
- Trading post domain (`tradingpost` scope: transactions, delivery box).
- Guild endpoints; PvP/WvW stats.
- Storing key permissions in the database (schema change) rather than live
  tokeninfo.
- Signed per-call token mechanism for an HTTP-connected bot.
