# GW2 Authenticated Account API Tools — Design

**Date:** 2026-07-27
**Status:** Approved (brainstorming session; revised after credible-challenge review)

## Goal

Let the agent answer questions with the user's own account context — "which
materials do I already have for crafting X?", "which dyes am I missing?",
"did I clear this week's raids?" — by adding authenticated GW2 API (`/v2`)
tools to the MCP server. Broad, thin coverage of the authenticated endpoints,
grouped into a small number of tools, plus two thin **public** recipe tools
needed to make crafting questions answerable. No crafting-tree math layer in
v1: the agent composes public item/recipe tools with the new account tools,
bounded by the existing `max_tool_rounds`; recursive recipe expansion and
choosing among multiple recipes for one output are explicitly agent
responsibilities in v1.

## What already exists (built on, not rebuilt)

- `/account` page stores a Fernet-encrypted GW2 API key per person
  (`persons.gw2_api_key_ciphertext`), validated against `/v2/tokeninfo` on
  save. Discord `/setkey` also stores keys. `decrypt_gw2_key` exists in
  `auth/crypto.py`.
- `account_info` MCP tool resolves the caller via OAuth access token
  (WorkOS `sub` → person) and reports non-secret status.
- Anonymous GW2 API client (`mcpserver/gw2api_client.py`) with build-id-keyed
  static caching (Postgres-backed via `PostgresCacheRepo`), plus public tools
  (`gw2api_tools.py`).
- Discord bot resolves Discord user → person itself and passes
  `UserContext(user_id, guild_id, person_id)` into `AgentCore`. Its MCP
  transport is in-memory (`MCP_SERVER_URL` unset; README states HTTP to the
  OAuth server is unsupported from the bot). The bot holds a per-user lock
  around each `/ask` run.
- The REPL adapter passes **no** `UserContext` today; it has no person
  identity.

## Architecture

Two new modules mirroring the existing anonymous split:

- **`mcpserver/gw2account_client.py`** — authenticated calls. Each request
  takes a decrypted key (`Authorization: Bearer <key>`) and uses the shared
  `httpx` client.
- **`mcpserver/gw2account_tools.py`** — grouped MCP tools, registered from
  `app.py` like `register_gw2api_tools`.

Plus two additions to the **anonymous** layer (`gw2api_client.py` /
`gw2api_tools.py`):

- `find_recipes_for_item(item_id)` — wraps `/v2/recipes/search?output=`,
  returns recipe IDs for recipes producing that item.
- `get_recipe(recipe_id)` — wraps `/v2/recipes/:id`, returns disciplines,
  min rating, output item, and ingredients with item IDs resolved to names.

These close the item-ID/recipe-ID gap: `/v2/account/recipes` holds recipe
IDs, while `search_items` returns item IDs.

### Caching and retention

- **Account data (private): in-memory only.** A new process-local TTL cache
  (dict-based), ~60 s, keyed `(person_id, path, params)`. Account responses
  are **never** written to the Postgres cache — bank contents, inventories,
  unlocks, and progress must not persist in the database, its backups, or
  operator view. Same-process key change/removal (`set_gw2_key`) invalidates
  the person's entries in that process's cache — both the hosted `/account`
  route and the Discord bot's `/setkey` do this, the latter by reaching the
  in-memory server's `DepsHolder` via the agent's client factory
  (`build_client_factory`'s `inmemory_server` attribute); across processes
  (bot vs hosted server), the 60 s TTL bounds staleness. Error responses are
  never cached.
- **Tokeninfo: in-memory, ~5 min per person**, refreshed immediately when a
  scope check disagrees with an upstream 403.
- **Static public data** (items, currencies, recipes, unlock catalogs) stays
  in the existing build-id-keyed Postgres cache — it is not private.
- Bulk ID resolution is chunked at the API limit of 200 ids per request.

### Identity resolution

One helper used by every account tool, in priority order:

1. **OAuth path** (hosted HTTP MCP clients, e.g. Claude):
   `get_access_token()` → WorkOS `sub` → person — the existing
   `account_info` mechanism.
2. **Trusted in-process path** (Discord bot): the agent's tool executor
   sends `person_id` as MCP request metadata
   (`meta={"gw2mcp_person_id": person_id}` on `AgentMcpClient.call_tool`).
   It is honored **only** by server instances built with
   `trust_caller_identity=True` — a keyword-only flag `create_server`
   accepts, set to `True` solely by `build_client_factory`'s in-memory
   branch. HTTP and stdio entrypoints never set the flag, so a remote
   caller who sends the same meta key is ignored: spoofing would require
   controlling the in-process server construction itself, which only this
   codebase's own agent factory does.
3. Neither present → the tool returns the existing "hosted server required"
   guidance (matches `account_info` today). The REPL takes this path in v1
   (it has no person identity); HTTP-connected agents without OAuth were
   already unsupported. No regression.

**Why not a contextvar.** An earlier design proposed a
`contextvars.ContextVar[str | None]` set by the executor around each
`call_tool`, on the assumption that fastmcp's in-memory transport shares
the caller's task context with the tool handler. A decision spike
(`tests/test_person_context.py`) disproved this empirically: fastmcp's
`Client.__aenter__` spawns the server's session task via
`asyncio.create_task`, which copies the context at task-creation time —
the value was already fixed before the executor's later `.set()` inside
the `async with Client(...)` block, so the tool handler always observed
`None`. Request metadata does not have that problem: it travels as part
of each `tools/call` JSON-RPC message and is exposed to the handler
per-call via fastmcp's own request-scoped `Context` (verified against
fastmcp 3.4.4: `context.request_context.meta`, reachable via a
`Context`-annotated tool parameter or
`fastmcp.server.dependencies.get_context()`; `meta` is an
`mcp.types.RequestParams.Meta` pydantic model with `extra="allow"`, so
extra keys like `gw2mcp_person_id` are read with `getattr`, not `.get`).

The key is decrypted only inside the tool call, used for the upstream
request, and never appears in tool output or LLM context. `person_id` is
likewise never an LLM-visible tool argument.

## Tool surface

| Tool | Params | Endpoints |
|---|---|---|
| `my_account` | `section: overview \| wallet` | `/v2/account`, `/v2/account/wallet` (currency IDs resolved to names) |
| `my_storage` | `section: bank \| materials \| shared`; `name_filter?: str` | `/v2/account/bank`, `/v2/account/materials`, `/v2/account/inventory` |
| `my_characters` | `name?: str`; `section: list \| overview \| inventory \| equipment \| crafting` | `/v2/characters`, `/v2/characters/:name/*` |
| `my_unlocks` | `kind: recipes \| dyes \| skins \| minis \| outfits \| gliders \| mounts \| home_nodes`; `name_filter?: str`; `check_ids?: list[int \| str]`; `list_missing?: bool` | `/v2/account/{recipes,dyes,skins,minis,outfits,gliders,mounts/types,home/nodes}` |
| `my_progress` | `kind: achievements \| masteries \| raids \| dungeons \| worldbosses \| mapchests \| wizards_vault`; `achievement_ids?: list[int]` | `/v2/account/achievements`, `/v2/account/masteries`, `/v2/account/raids`, `/v2/account/dungeons`, `/v2/account/worldbosses`, `/v2/account/mapchests`, `/v2/account/wizardsvault/*` |

### Required-scope registry

Every operation maps to its full required-permission set (baseline `account`
is required by all `/v2/account*` and `/v2/characters*` endpoints). This
registry drives permission errors (below) and is tested per row:

| Operation | Required GW2 key permissions |
|---|---|
| `my_account overview` | `account` |
| `my_account wallet` | `account`, `wallet` |
| `my_storage bank / materials / shared` | `account`, `inventories` |
| `my_characters list / overview / crafting` | `account`, `characters` |
| `my_characters inventory` | `account`, `characters`, `inventories` |
| `my_characters equipment` | `account`, `characters`, and (`inventories` or `builds`) |
| `my_unlocks recipes/dyes/skins/minis/outfits/gliders/mounts` | `account`, `unlocks` |
| `my_unlocks home_nodes` | `account`, `progression`, `unlocks` |
| `my_progress` (all kinds) | `account`, `progression` |

### Response-shaping rules (token budget, per the `demote_tables` lesson)

- **Concrete limits:** ≤100 entries per response, with `truncated: true`
  and a "narrow with name_filter / fewer ids" note when cut. ≤50 ids for
  `check_ids` and `achievement_ids` (more → structured error, no upstream
  call). ≤8 upstream HTTP requests per tool invocation (account call plus
  chunked static resolution); resolution beyond that budget degrades to raw
  IDs with a note rather than failing.
- **Storage/inventory aggregation semantics:** entries with no equipment
  metadata (no upgrades, infusions, selected stats, skin override, or
  charges) are summed by item ID (binding kept as a field, aggregated per
  binding value). Entries carrying such metadata are preserved
  individually with that metadata. Character `equipment` always preserves
  slot, tab/location, upgrades, infusions, and stats — never aggregated.
- **Characters:** `section=list` ignores `name`; every other section
  requires `name` (structured error naming the available characters if the
  name doesn't match).
- **Unlocks:** default (no params) returns counts only (skins/recipes
  number in the thousands). `check_ids` answers membership
  (`unlocked: true/false` per ID; mount types and home nodes use string
  IDs). `list_missing: true` is supported **only** for bounded-catalog
  kinds — dyes, minis, outfits, gliders, mounts, home_nodes — by
  subtracting the unlocked set from the public catalog (`/v2/colors`,
  `/v2/minis`, ..., build-id-cached); for skins and recipes it returns a
  structured "not supported for this kind" error. `name_filter` applies to
  resolved names in both unlocked and missing listings.
- **Achievements:** `achievement_ids` is required for `kind=achievements`
  (the full account list is thousands of entries); the agent finds IDs via
  existing wiki/public tools. Small kinds (raids, dungeons, masteries,
  worldbosses, mapchests, wizards_vault) return whole.

### `account_info` extension

`account_info` additionally reports the stored key's permission scopes via
the cached `/v2/tokeninfo` result, so the agent can explain up front why a
domain is unavailable. No database schema change in v1.

### Known API limitation (explicit)

The GW2 API does **not** expose per-map or world-completion percentages.
"Completion" questions are answered via achievements, worldbosses,
mapchests, and masteries. Do not design against a phantom completion
endpoint.

## Data flow example

Discord: "what do I need to craft Bolt of Damask?" → gate admits → executor
attaches `person_id` as request metadata per call → agent:
`search_items("Bolt of Damask")` → item ID → `find_recipes_for_item(item_id)`
→ recipe ID(s) → `get_recipe(recipe_id)` → ingredients →
`my_unlocks(kind=recipes, check_ids=[recipe_id])` → known? →
`my_storage(section=materials, name_filter=...)` /
`my_storage(section=bank, ...)` → agent computes have/need for the
top-level recipe (deeper sub-recipe expansion is best-effort within
`max_tool_rounds`) → ephemeral answer. No bot changes beyond the
executor's per-call request metadata.

## Error handling (fail closed, actionable, never fabricate)

| State | Behavior |
|---|---|
| No identity (HTTP client without OAuth; REPL) | Existing "hosted server required" note |
| Person known, no key stored | Normal result: `{"gw2_key_stored": false, "action": "store a key at <public_base_url>/account"}` — agent relays instructions |
| Decrypt failure | Treated as absent (existing `decrypt_gw2_key` behavior), logged |
| GW2 401 (invalid/revoked key) | "Your key no longer works — re-save at /account" |
| Missing permission(s) | Registry-driven: `missing = required − granted` from cached tokeninfo; names **all** missing scopes: "your key lacks `characters`, `inventories`; save a key with those permissions". Tokeninfo unavailable → fall back to upstream 403 body text (`requires scope X`); both unavailable → generic "permission problem — check your key at /account" |
| GW2 429 | `ToolError` surfacing `Retry-After` ("GW2 API rate limit — try again in Ns"); no automatic retry |
| GW2 5xx / timeout | `ToolError` "GW2 API unavailable — try again later" |

Permission checks run **before** the upstream call when tokeninfo is cached
(cheap, precise); an upstream 403 that contradicts the cached grant
triggers a tokeninfo refresh and re-evaluation.

Rate budget: GW2 allows ~300 req/min; 60 s account caching, the ≤8
upstream-calls-per-invocation cap, and 200-id chunking keep usage far below
it. Request coalescing for concurrent identical calls is deliberately
omitted in v1: the bot serializes per-user runs (`user_locks`) and the
cache absorbs repeats.

## Privacy

Account-derived data flows only into the requesting user's ephemeral `/ask`
responses. It is cached in process memory only (never Postgres — see
Caching and retention). Any future "post publicly / share answer" feature
must exclude answers containing account-derived data.

## Testing

pytest with mocked GW2 HTTP responses, following existing test patterns:

- Identity resolution: OAuth path, trusted-request-meta path, neither; an
  untrusted server ignores the same meta key sent by the caller
  (spoof-proof); meta-shape edge cases (absent, empty string, non-str);
  two concurrent executors for different persons stay isolated; executor
  error conversion still passes person_id through; REPL/no-person →
  no-identity response.
- Required-scope registry: one test per (operation, permission-set) row,
  including multi-scope-missing messages and the equipment
  `inventories`-or-`builds` alternative.
- Error mapping: no key, 401, missing-permission (registry, 403-fallback,
  both-unavailable), 429 with Retry-After, 5xx.
- Storage shaping: empty-slot dropping, commodity vs metadata-bearing
  aggregation, binding grouping, name resolution, `name_filter`, 100-entry
  truncation flag, 50-id input rejection, ≤8-upstream-call degradation to
  raw IDs.
- Unlocks: `check_ids` membership including string IDs (mounts,
  home_nodes); `list_missing` catalog subtraction for bounded kinds;
  structured error for `list_missing` on skins/recipes.
- Recipe tools: `find_recipes_for_item` / `get_recipe` resolution,
  ingredient name resolution.
- Caching: account cache is in-memory (Postgres cache never touched by
  account paths — asserted); isolation between two persons; 60 s TTL
  expiry; invalidation on key change; errors not cached; tokeninfo refresh
  on 403 contradiction.
- Manual: REPL smoke test is not applicable for account tools (no
  identity); Discord smoke test with a real key covers the trusted path,
  hosted-MCP smoke test covers the OAuth path.

## Out of scope (later slices)

- Crafting tree math (recursive recipe expansion with have/need rollup) as a
  dedicated tool.
- Trading post domain (`tradingpost` scope: transactions, delivery box).
- Guild endpoints; PvP/WvW stats.
- Storing key permissions in the database (schema change) rather than live
  tokeninfo.
- Signed per-call token mechanism for an HTTP-connected bot.
- REPL person identity (e.g. a `--person` flag) if local account testing is
  wanted later.
- Request coalescing for concurrent identical upstream calls.
