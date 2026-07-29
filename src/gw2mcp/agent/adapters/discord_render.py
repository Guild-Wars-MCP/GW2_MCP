"""Pure text rendering for the Discord adapter: message chunking, Sources
formatting, gate-verdict copy, /about text. No discord.py imports — testable
with plain strings."""

from __future__ import annotations

import re

from gw2mcp.agent.gating import Verdict
from gw2mcp.agent.types import Citation, Progress
from gw2mcp.common.settings import Settings

DISCORD_MESSAGE_LIMIT = 2000
PROGRESS_LINE_LIMIT = 200  # a status line, never a wall

ABOUT_TEXT = (
    "**GW2 Answers Bot**\n"
    "An AI assistant that answers Guild Wars 2 questions from the official "
    "wiki and the official GW2 API, with citations back to the wiki.\n\n"
    "**Data sources:** the [Guild Wars 2 Wiki](https://wiki.guildwars2.com/) "
    "(content licensed under the "
    "[GFDL](https://wiki.guildwars2.com/wiki/Guild_Wars_2_Wiki:Copyrights)) "
    "and the [official GW2 API](https://api.guildwars2.com/v2).\n\n"
    "Not affiliated with, endorsed by, or sponsored by ArenaNet or NCSOFT. "
    "Guild Wars 2 is a trademark of ArenaNet, LLC."
)

ERROR_TEXT = "Sorry — something went wrong handling your question. Please try again."


def render_sources(citations: list[Citation]) -> str:
    if not citations:
        return ""
    lines = "\n".join(f"- [{c.title}]({c.url})" for c in citations)
    return f"**Sources**\n{lines}"


_SEPARATOR_CELL_RE = re.compile(r":?-+:?")
_SKIPPED_CELLS = {"", "-", "—", "–"}  # em/en dash "no value" cells


def demote_tables(text: str) -> str:
    """Rewrite markdown pipe tables as one structured line per row.

    Discord shows pipe tables as raw text, and the code-block workaround
    breaks <t:...> timestamps, bold, and code spans — so each data row
    becomes "**first cell** — Header: value · Header: value", with the
    header and separator rows dropped. Content inside fenced code blocks
    and anything not shaped like a table (header + separator + rows)
    passes through unchanged.
    """
    lines = text.split("\n")
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif (
            not in_fence
            and _is_pipe_row(line)
            and i + 1 < len(lines)
            and _is_separator_row(lines[i + 1])
        ):
            headers = _cells(line)
            i += 2
            while i < len(lines) and _is_pipe_row(lines[i]):
                out.append(_row_line(headers, _cells(lines[i])))
                i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _is_pipe_row(line: str) -> bool:
    return line.strip().startswith("|")


def _is_separator_row(line: str) -> bool:
    if not _is_pipe_row(line):
        return False
    cells = _cells(line)
    return bool(cells) and all(_SEPARATOR_CELL_RE.fullmatch(c) for c in cells)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _row_line(headers: list[str], cells: list[str]) -> str:
    first = cells[0]
    if first and not (first.startswith("**") and first.endswith("**")):
        first = f"**{first}**"
    pairs = []
    for j, cell in enumerate(cells[1:], start=1):
        if cell in _SKIPPED_CELLS:
            continue
        label = headers[j] if j < len(headers) else ""
        pairs.append(f"{label}: {cell}" if label else cell)
    if not pairs:
        return first
    return f"{first} — {' · '.join(pairs)}" if first else " · ".join(pairs)


def render_answer_chunks(
    text: str, citations: list[Citation], limit: int = DISCORD_MESSAGE_LIMIT
) -> list[str]:
    """Ordered message bodies for one answer, each <= limit chars.

    Body text splits at paragraph/sentence boundaries; the Sources block is
    appended to the last body chunk when it fits, else sent as its own
    trailing chunk(s) split only between whole citation lines — a markdown
    link is never cut mid-way.
    """
    body = demote_tables(text).strip()
    body_chunks = _chunk_text(body, limit) if body else []
    sources = render_sources(citations)
    if not sources:
        return body_chunks or [""]

    last = body_chunks[-1] if body_chunks else ""
    combined = f"{last}\n\n{sources}" if last else sources
    if len(combined) <= limit:
        return body_chunks[:-1] + [combined] if body_chunks else [combined]
    return body_chunks + _chunk_sources(sources, limit)


def _chunk_text(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = _best_break(remaining, limit)
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _best_break(text: str, limit: int) -> int:
    """Best split point within the first `limit` chars: paragraph, then
    sentence end, then any newline, then a hard cut."""
    window = text[:limit]
    idx = window.rfind("\n\n")
    if idx > limit * 0.5:
        return idx
    idx = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
    if idx > limit * 0.5:
        return idx + 1
    idx = window.rfind("\n")
    if idx > 0:
        return idx
    return limit


def _chunk_sources(sources: str, limit: int) -> list[str]:
    header, *entries = sources.split("\n")
    chunks: list[str] = []
    current = header
    for line in entries:
        candidate = f"{current}\n{line}"
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = f"{header}\n{line}"
    chunks.append(current)
    return chunks


def render_progress(progress: Progress) -> str:
    """One status line for the deferred /gw2 message while the agent works.

    Each tool call shows as name("primary arg") using its first string arg
    (bare name when it has none); the list truncates with "…" so the whole
    line stays within PROGRESS_LINE_LIMIT.
    """
    calls = []
    for name, args in progress.tool_calls:
        arg = next((v for v in args.values() if isinstance(v, str)), None)
        calls.append(f'{name}("{arg}")' if arg is not None else name)

    if progress.pages_read == 1:
        suffix = " · 1 page read"
    elif progress.pages_read > 1:
        suffix = f" · {progress.pages_read} pages read"
    else:
        suffix = ""

    prefix = f"🔍 Researching… round {progress.round_no}/{progress.max_rounds} — "
    budget = PROGRESS_LINE_LIMIT - len(prefix) - len(suffix)
    shown = list(calls)
    while shown and len(", ".join(shown + ["…"] if len(shown) < len(calls) else shown)) > budget:
        shown.pop()
    if len(shown) < len(calls):
        shown.append("…")
    return f"{prefix}{', '.join(shown)}{suffix}"


def _fmt_window(seconds: float) -> str:
    minutes = seconds / 60
    return f"{minutes:.0f} minutes" if minutes < 60 else f"{minutes / 60:.0f} hour(s)"


def gate_message(verdict: Verdict, settings: Settings) -> str:
    s = settings
    if verdict is Verdict.USER_RATE_LIMITED:
        return (
            f"Slow down — you've asked {s.rate_limit_user_max} questions in the "
            f"last {_fmt_window(s.rate_limit_user_window_s)}. Try again shortly."
        )
    if verdict is Verdict.GUILD_RATE_LIMITED:
        return (
            f"This server has hit its question limit ({s.rate_limit_guild_max} per "
            f"{_fmt_window(s.rate_limit_guild_window_s)}). Try again later."
        )
    if verdict is Verdict.BUDGET_EXCEEDED:
        return (
            "This bot has reached its answer budget for the month, so it can't "
            "take questions right now — sorry! It resets next month."
        )
    if verdict is Verdict.UNAVAILABLE:
        return "I'm temporarily unavailable. Please try again in a few minutes."
    return ""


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
UNLINK_DONE = (
    "Discord disconnected. Your account, stored GW2 API key, and history remain — manage "
    "or delete them on the /account page. Use /link any time to re-link."
)
UNLINK_NOT_LINKED = "Nothing to unlink — this Discord account isn't linked."
RESET_DONE = "Conversation cleared — your next /gw2 starts fresh."


def setkey_retired_message(account_url: str) -> str:
    return (
        "GW2 API key storage has moved to the browser: "
        f"{account_url} — keys are validated with the GW2 API and encrypted at "
        "rest there, and Discord never processes them. A previously stored key "
        "keeps working; manage or remove it on that page."
    )


def link_message(url: str) -> str:
    return (
        "Link your account: open this URL (valid for 10 minutes, only you can see "
        f"this message):\n{url}"
    )


def whoami_message(tier: str, has_key: bool) -> str:
    key_line = "GW2 API key: stored (encrypted)" if has_key else "no GW2 API key stored"
    return f"Linked ✅ — tier: **{tier}**. {key_line}."
