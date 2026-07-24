# Discord-friendly tabular output

**Date:** 2026-07-24
**Status:** Approved

## Problem

Discord does not render markdown tables. When an answer contains tabular data
(e.g. the event-timer "what's happening now" answer), the model emits a pipe
table (`| Event | Zone | Ends | Chat Code |` + `|---|---|...|` + rows) and
Discord displays the raw pipes — unreadable (see screenshot from 2026-07-24).

A code-block ASCII table is not an acceptable fix: Discord does not render
`<t:...>` timestamp markup, bold, or inline code spans inside code blocks, and
event answers depend on all three (SYSTEM_PROMPT_V4/V5).

## Decision

Target format is **structured lines** — one markdown line per table row,
rendered at two layers:

1. **Prompt layer (probabilistic):** steer the model to never emit pipe tables
   in chat output.
2. **Renderer layer (deterministic safety net):** the Discord adapter converts
   any pipe table that slips through into structured lines before chunking.

This mirrors the existing split: prompts shape behavior, the rendering adapter
enforces surface constraints (cf. spec §6.5, length limits).

## 1. Prompt: `SYSTEM_PROMPT_V6`

Follow the versioning convention in `src/gw2mcp/agent/prompts.py`: add
`SYSTEM_PROMPT_V6 = SYSTEM_PROMPT_V5 + ...`, repoint `CURRENT_SYSTEM_PROMPT`.
Never edit shipped versions.

New rule **8. FORMATTING**:

- Chat surfaces do not render markdown tables; never emit pipe tables.
- For tabular data, write one line per row: the row's key item in bold,
  remaining fields inline separated by `·`, e.g.
  `**Ley-Line Anomaly** — Timberline Falls · ends <t:...:t> (<t:...:R>) · [&BEwCAAA=]`
- Section headings are a bold line, not a table header row.

## 2. Renderer safety net: `demote_tables`

New pure function in `src/gw2mcp/agent/adapters/discord_render.py`:

```
def demote_tables(text: str) -> str
```

Called at the top of `render_answer_chunks` on the answer body, before
chunking.

**Detection.** A table block is a run of consecutive lines that each start
with `|` (after optional leading whitespace), where the second line is a
separator row (cells matching only dashes/colons, e.g. `|---|:--:|`). Minimum
shape: header line + separator line + ≥1 data row.

**Rewrite.** Each data row becomes one line:

- First cell in bold: `**<cell 1>**`
- Remaining cells as `Header: value` pairs joined with ` · `, using the
  corresponding header cell as the label.
- Cells that are empty or a bare dash (`-`, `—`, `–`) are skipped.
- Rows are joined by single newlines; the header and separator rows are
  dropped (headers survive as the inline labels).

Example:

```
| Event | Zone | Ends | Chat Code |
|---|---|---|---|
| **Dragon's Stand** | Dragon's Stand (HoT) | <t:1:t> | [&BBAIAAA=] |
```

becomes

```
**Dragon's Stand** — Zone: Dragon's Stand (HoT) · Ends: <t:1:t> · Chat Code: [&BBAIAAA=]
```

(If the first cell already carries bold markers, don't double-wrap. The
` — ` separator follows the bold first cell; subsequent pairs use ` · `.)

**Pass-through guarantees.** Anything not matching the detection shape is
returned untouched: prose containing `|`, code spans/blocks with pipes,
tables missing a separator row, a lone header+separator with no data rows.
Ragged rows (cell count ≠ header count) are handled positionally: extra
cells get no label, missing cells are skipped — the block is still
converted, never dropped.

## 3. Tests

In `tests/test_discord_render.py`:

- Basic table → structured lines; header/separator rows dropped.
- Timestamps, bold, and chat-code spans in cells preserved verbatim.
- Empty/dash cells skipped.
- Non-table pipes (prose, code blocks) untouched.
- Table missing separator row untouched.
- Surrounding prose before/after a table preserved.
- Converted output flows through `render_answer_chunks` and respects the
  2000-char limit.

In `tests/test_prompts.py`: `CURRENT_SYSTEM_PROMPT` is V6 and contains the
formatting rule (matching the existing prompt-test style).

## Non-goals

- No Discord embeds or structured model output.
- No REPL adapter changes (structured lines read fine in a terminal; the
  safety net stays Discord-only).
