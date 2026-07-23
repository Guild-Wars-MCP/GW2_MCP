"""Pure text rendering for the Discord adapter: message chunking, Sources
formatting, gate-verdict copy, /about text. No discord.py imports — testable
with plain strings."""

from __future__ import annotations

from gw2mcp.agent.gating import Verdict
from gw2mcp.agent.types import Citation
from gw2mcp.common.settings import Settings

DISCORD_MESSAGE_LIMIT = 2000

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


def render_answer_chunks(
    text: str, citations: list[Citation], limit: int = DISCORD_MESSAGE_LIMIT
) -> list[str]:
    """Ordered message bodies for one answer, each <= limit chars.

    Body text splits at paragraph/sentence boundaries; the Sources block is
    appended to the last body chunk when it fits, else sent as its own
    trailing chunk(s) split only between whole citation lines — a markdown
    link is never cut mid-way.
    """
    body = text.strip()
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
