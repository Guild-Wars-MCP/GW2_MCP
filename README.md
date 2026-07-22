# gw2mcp — GW2 Wiki Answers

An agentic AI assistant that answers Guild Wars 2 questions from authoritative
sources: the [official wiki](https://wiki.guildwars2.com) and the
[official GW2 API](https://api.guildwars2.com/v2), with citations back to the
wiki. Spec: [`specs/gw2-agentic-ai-spec.md`](specs/gw2-agentic-ai-spec.md).

Two components, one repo:

- **MCP tool server** (`gw2mcp-server`) — a [FastMCP](https://gofastmcp.com)
  server exposing wiki search/fetch and GW2 API tools (items, skills, live
  trading-post prices, daily fractals) to *any* MCP client: Claude
  Desktop/Code, ChatGPT, Gemini, or our own agent.
- **Agent core + REPL** (`gw2mcp-repl`) — the Anthropic tool-use loop that
  turns "question in" into "grounded answer + citations out". Transport-
  agnostic: the terminal REPL today, a Discord adapter in Phase 2.

```
REPL / (Discord later)          any MCP client (Claude, ChatGPT, Gemini)
        │                                        │
   Agent core (Anthropic SDK)                    │
        │  MCP: in-memory (default) or HTTP      │  MCP: stdio or HTTP
        └────────────────┬───────────────────────┘
                 FastMCP server (gw2mcp)
                 wiki_search · wiki_get_page · search_items · get_item
                 get_item_prices · search_skills · get_skill · get_build_id
                 get_daily_fractals
                          │
                 Supabase Postgres (TTL cache · name index · run traces)
```

## Setup

Prereqs: [uv](https://docs.astral.sh/uv/), [Supabase CLI](https://supabase.com/docs/guides/local-development), Docker (for local Supabase).

```sh
supabase start            # local Postgres on 127.0.0.1:54322
supabase migration up     # create cache/name-index/run-trace tables
uv sync --all-groups
cp .env.example .env      # then fill in ANTHROPIC_API_KEY
```

Every config variable the code reads is documented in
[`.env.example`](.env.example) (optional tunables are listed commented-out with
their defaults). Secrets live only in `.env` (gitignored) — never commit them.

## Run

```sh
uv run gw2mcp-repl                      # terminal REPL (agent + in-process server)
uv run gw2mcp-server                    # MCP server over stdio (Claude Desktop/Code)
uv run gw2mcp-server --transport http   # MCP server over streamable HTTP :8720
```

To point an external MCP client at the server, use stdio config
(`command: uv, args: [run, gw2mcp-server]`, cwd this repo) or the HTTP URL
`http://127.0.0.1:8720/mcp`.

To run the agent against a separately running server instead of in-process,
set `MCP_SERVER_URL` in `.env`.

## Eval

```sh
uv run python eval/run_eval.py              # full 25-question set, manual scoring
uv run python eval/run_eval.py --category live --limit 2
```

The question set (`eval/questions.yaml`) is versioned; re-run it on every
significant prompt/tool change. Results land in `eval/results/*.jsonl`.

**Baseline (2026-07-22, claude-sonnet-5, prompt v1):** 21/25 pass (84%),
3 partial, 1 fail · median latency 12.0s (target ≤15s ✓) · avg cost
$0.0621/question (target ≤$0.06, marginal). The fail + 2 partials traced to a
wikitext-cleaner bug that stripped inline cost templates (`{{gold|…}}`,
`{{item icon|…}}`); fixed after this run — re-run the eval to record a v2
baseline against the ≥90% target.

## Model

`MODEL_ID` env var, default **`claude-sonnet-5`** ($3/M input, $15/M output) —
the current best price/quality Sonnet-class model per the spec's cost target
(≤ $0.06/question). All agent code is model-agnostic; pricing for cost
accounting lives in `src/gw2mcp/agent/costs.py`.

## Tests

```sh
uv run pytest            # fully offline: respx-mocked HTTP, in-memory MCP, fake cache
```

## Observability

Every run writes one JSON line to `logs/runs.jsonl` (every tool call, tokens,
cost, latency) and a queryable row to the `run_traces` table in Postgres —
the table Phase 2 rate limits and the budget kill-switch will aggregate over.

## Politeness & attribution

- Wiki requests carry a descriptive User-Agent and are limited to ≤ 2 req/s.
- Wiki content is cached (pages 24h, search 1h); GW2 API static data is cached
  keyed to the game build; prices for 5 minutes.
- Wiki content is [GFDL](https://wiki.guildwars2.com/wiki/Guild_Wars_2_Wiki:Copyrights);
  this project is not affiliated with ArenaNet.
