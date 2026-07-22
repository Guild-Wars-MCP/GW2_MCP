# Event timer MCP tool — design

Date: 2026-07-22
Status: approved (approach + design approved in session)

## Problem

The Discord bot could not answer "when is the next Battle for the Jade Sea?"
Wiki pages render event schedules with `{{Event timer|<zone>}}`, a JavaScript
widget that computes times in the browser. `wiki_get_page` returns raw
wikitext, so the schedule section contains no times at all.

The widget's data source is machine-readable and fetchable through the same
MediaWiki API we already use:
`Widget:Event timer/data.json` (`action=parse&page=Widget:Event timer/data.json&prop=wikitext`).

## Data format (verified against live wiki, data version v5.2)

Top level: `{"config": {"version": "v5.2", ...}, "events": {<zone-key>: <zone>}}`.

Zone: `{"category": str, "name": str, "link"?: str, "segments": {<id>: seg},
"sequences": {"partial": [...], "pattern": [...]}}`.

Segment: `{"name": str, "link"?: str, "chatlink"?: str, "bg": ...}`.

Sequence entry: `{"r": <segment id as int>, "d": <duration, minutes>}`.

Schedule semantics (verified against Widget:Event timer JS):

- Each UTC day is independent: `partial` plays once starting 00:00 UTC, then
  `pattern` repeats to fill the remaining 24h. Entries overshooting midnight
  are clipped; the next day restarts from `partial`.
- A sequence entry is a **gap** (nothing running) when its `r` id is missing
  from `segments` or the referenced segment's `name` is empty (id `0` is the
  common filler).
- `core-hwb` has a full-day `partial` and an **empty** `pattern` (daily,
  non-repeating). Handle empty pattern; skip a zone only if it produces no
  named occurrences at all.
- Zone `"t"` is a blank spacer (empty `name`/`category`) — skip zones with an
  empty `name`.
- Verified example `eod-de`: pattern (Prep 5, Jade Maw 8, Prep 32, Jade Maw 8,
  Prep 7, Battle 60) = 120 min ⇒ "The Battle for the Jade Sea" starts at
  :00 of every odd UTC hour, 60 min duration.

## Components

### 1. `Settings` (`common/settings.py`)

New field: `wiki_timer_ttl_s: int = 6 * 3600`.

### 2. `WikiClient.event_timer_data()` (`mcpserver/wiki_client.py`)

Fetches the data.json page via existing `_call_api` (shared rate limiter),
extracts `parse.wikitext["*"]`, `json.loads` it, returns the dict. Cached via
`cached_call(cache, "wiki_timer", "data", wiki_timer_ttl_s, ...)`. Malformed
JSON or API error → `WikiUnavailable`.

### 3. `mcpserver/event_timer.py` — pure computation, no I/O

- `build_day_schedule(zone) -> list[(start_min, duration_min, segment_id)]`
  named (non-gap) entries only, clipped at 1440.
- `find_matches(data, query) -> list[match]`. Case-insensitive substring match
  of query against segment names, zone names, and zone `link`. Query matching
  a zone name/link returns every distinct named segment of that zone. Results
  deduped per (zone, segment name), capped at 8 matches.
- `next_occurrences(data, query, now, count) -> dict` — for each match,
  the in-progress occurrence (if any) plus the next `count` starts, scanning
  successive UTC days.
- No match → raise `EventTimerNoMatch(msg)` whose message lists available
  zone names + categories so the model can retry with a better query.

### 4. Tool registration (`mcpserver/wiki_tools.py`)

```
get_event_timer(query: str, count: int = 3) -> dict
```

Returns:

```json
{"query": "...", "now_utc": "...", "data_version": "v5.2",
 "matches": [{"zone": "Dragon's End", "category": "End of Dragons",
   "event": "The Battle for the Jade Sea", "chatlink": "[&BKIMAAA=]",
   "occurrences": [{"start_utc": "2026-07-22T21:00:00Z",
     "start_unix": 1784840400, "duration_minutes": 60,
     "starts_in_minutes": 34, "in_progress": false}]}]}
```

`count` clamped to 1..10. `EventTimerNoMatch` and `WikiError` → `ToolError`
(honest, model-readable). Docstring tells the model: use this for any
"when is the next X" / schedule question; never the wiki page timers.

### 5. Prompt updates (`agent/prompts.py`)

- New `SYSTEM_PROMPT_V4` (prompts are versioned, never edited in place): for
  event schedule / "when is the next X" questions use `get_event_timer`; wiki
  pages cannot show timer tables.
- There is no per-adapter prompt variant in the codebase (`UserContext`
  deliberately never enters LLM context), so instead of building that
  plumbing the shared prompt instructs: render each start time as Discord
  timestamp markup `<t:START_UNIX:t>` / `<t:START_UNIX:R>` followed by the
  UTC time in parentheses. Discord renders viewer-local times; the REPL and
  other surfaces still get a readable UTC answer.

## Error handling

- Wiki unreachable / malformed data.json → `WikiUnavailable` → `ToolError`.
- No match → `ToolError` listing valid zone names/categories.
- Zones/segments that fail the shape assumptions are skipped, never fatal:
  one bad zone must not break the whole tool.

## Testing

- `tests/test_event_timer.py` — pure math against a fixture containing real
  `eod-de`, `core-hwb` (partial-only), a festival zone with filler id 0, and
  the `"t"` spacer. Frozen `now`. Asserts the exact eod-de sequence
  (13:00/13:05/13:13/13:45/13:53/14:00 local == 20:00…21:00 UTC pattern),
  in-progress detection, midnight clipping, day rollover, no-match error.
- `tests/test_wiki_client.py` — `event_timer_data()` parse + cache behavior
  (existing fake-transport pattern).
- `tests/test_mcp_server.py` — `get_event_timer` registered and returns the
  contract shape via in-memory client.

## Out of scope

- No new HTTP paths, no headless browser, no hard-coded schedules.
- Bot-side rendering changes: none needed (`discord_render` passes `<t:...>`
  markup through untouched).
