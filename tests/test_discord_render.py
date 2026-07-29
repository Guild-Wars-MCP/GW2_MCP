"""Pure rendering: chunking invariants, Sources placement, gate copy."""

from __future__ import annotations

import re

from gw2mcp.agent.adapters.discord_render import (
    ALREADY_LINKED_TEXT,
    DISCORD_MESSAGE_LIMIT,
    LINK_NOT_CONFIGURED,
    LINK_UNAVAILABLE,
    UNLINK_DONE,
    UNLINK_NOT_LINKED,
    WHOAMI_UNLINKED,
    demote_tables,
    gate_message,
    link_message,
    render_answer_chunks,
    render_progress,
    render_sources,
    setkey_retired_message,
    whoami_message,
)
from gw2mcp.agent.gating import Verdict
from gw2mcp.agent.types import Citation, Progress

CITES = [
    Citation(title="Meteor Shower", url="https://wiki.guildwars2.com/wiki/Meteor_Shower"),
    Citation(title="Staff", url="https://wiki.guildwars2.com/wiki/Staff"),
]

_LINK_RE = re.compile(r"\[[^\]]+\]\([^)]+\)")


def _assert_invariants(chunks: list[str]):
    assert chunks, "never returns an empty list"
    for c in chunks:
        assert len(c) <= DISCORD_MESSAGE_LIMIT


def test_short_answer_single_chunk_with_sources():
    chunks = render_answer_chunks("Meteor Shower is an elementalist skill.", CITES)
    _assert_invariants(chunks)
    assert len(chunks) == 1
    assert "**Sources**" in chunks[0]
    assert "[Meteor Shower](https://wiki.guildwars2.com/wiki/Meteor_Shower)" in chunks[0]


def test_no_citations_no_sources_heading():
    chunks = render_answer_chunks("Some answer.", [])
    _assert_invariants(chunks)
    assert "Sources" not in chunks[0]
    assert render_sources([]) == ""


def test_long_answer_splits_on_paragraph_boundary():
    paragraphs = [f"Paragraph {i}. " + "word " * 80 for i in range(10)]
    text = "\n\n".join(paragraphs)
    chunks = render_answer_chunks(text, CITES)
    _assert_invariants(chunks)
    assert len(chunks) > 1
    # Paragraph-boundary splits: no chunk starts or ends mid-word.
    for c in chunks[:-1]:
        assert not c.endswith(" ")
    # Sources survive intact in the final chunk.
    assert "**Sources**" in chunks[-1]


def test_sources_get_own_chunk_when_last_body_chunk_is_full():
    text = "x" * (DISCORD_MESSAGE_LIMIT - 10)  # unbreakable, nearly-full body
    chunks = render_answer_chunks(text, CITES)
    _assert_invariants(chunks)
    assert chunks[-1].startswith("**Sources**")


def test_many_citations_split_between_whole_lines():
    cites = [
        Citation(title=f"Page {i} with a fairly long title indeed", url=f"https://wiki.guildwars2.com/wiki/Page_{i}")
        for i in range(60)
    ]
    chunks = render_answer_chunks("Short.", cites)
    _assert_invariants(chunks)
    joined = "\n".join(chunks)
    # Every markdown link appears whole somewhere — never cut mid-link.
    assert len(_LINK_RE.findall(joined)) == len(cites)
    for c in chunks:
        if c.startswith("**Sources**"):
            for line in c.split("\n")[1:]:
                assert _LINK_RE.fullmatch(line.removeprefix("- "))


def test_pathological_unbreakable_text_hard_cuts():
    chunks = render_answer_chunks("x" * (DISCORD_MESSAGE_LIMIT * 2 + 100), [])
    _assert_invariants(chunks)
    assert len(chunks) == 3


def test_empty_answer_still_yields_a_chunk():
    assert render_answer_chunks("", []) == [""]
    chunks = render_answer_chunks("", CITES)
    _assert_invariants(chunks)
    assert chunks[0].startswith("**Sources**")


EVENT_TABLE = (
    "| Event | Zone | Ends | Chat Code |\n"
    "|---|---|---|---|\n"
    "| **Dragon's Stand** | Dragon's Stand (HoT) | <t:1784840400:t> | `[&BBAIAAA=]` |\n"
    "| Crash Site | Dry Top (LW S2) | <t:1784837400:t> | — |\n"
)


def test_demote_tables_rewrites_rows_as_structured_lines():
    out = demote_tables(EVENT_TABLE)
    assert "|" not in out
    assert "---" not in out
    lines = out.strip().split("\n")
    assert lines[0] == (
        "**Dragon's Stand** — Zone: Dragon's Stand (HoT) · "
        "Ends: <t:1784840400:t> · Chat Code: `[&BBAIAAA=]`"
    )


def test_demote_tables_bolds_plain_first_cell_and_skips_dash_cells():
    out = demote_tables(EVENT_TABLE)
    crash = out.strip().split("\n")[1]
    assert crash.startswith("**Crash Site**")
    # The em-dash "no chat code" cell is dropped, not rendered as a pair.
    assert "Chat Code" not in crash


def test_demote_tables_preserves_markup_verbatim():
    out = demote_tables(EVENT_TABLE)
    assert "<t:1784840400:t>" in out
    assert "`[&BBAIAAA=]`" in out
    # Already-bold first cell is not double-wrapped.
    assert "****" not in out


def test_demote_tables_keeps_surrounding_prose():
    text = f"Here's what's on:\n\n{EVENT_TABLE}\nMore info below."
    out = demote_tables(text)
    assert out.startswith("Here's what's on:")
    assert out.rstrip().endswith("More info below.")


def test_demote_tables_ignores_non_table_pipes():
    prose = "Use `a | b` in shell pipelines.\nEither cats | or dogs.\n"
    assert demote_tables(prose) == prose
    fenced = "```\n| Event | Zone |\n|---|---|\n| A | B |\n```\n"
    assert demote_tables(fenced) == fenced


def test_demote_tables_requires_separator_row():
    no_sep = "| Event | Zone |\n| A | B |\n"
    assert demote_tables(no_sep) == no_sep


def test_demote_tables_handles_ragged_rows():
    ragged = (
        "| Event | Zone |\n"
        "|---|---|\n"
        "| Solo |\n"
        "| Trio | Verdant Brink | extra |\n"
    )
    out = demote_tables(ragged)
    assert "|" not in out
    assert "**Solo**" in out
    assert "**Trio** — Zone: Verdant Brink · extra" in out


def test_render_answer_chunks_demotes_tables():
    rows = "\n".join(
        f"| Event number {i} with a longish name | Zone {i} | <t:{1784840400 + i}:t> |"
        for i in range(60)
    )
    text = f"| Event | Zone | Ends |\n|---|---|---|\n{rows}"
    chunks = render_answer_chunks(text, CITES)
    _assert_invariants(chunks)
    joined = "\n".join(chunks)
    assert "|---|" not in joined
    assert "**Event number 0 with a longish name**" in joined


def _progress(**overrides) -> Progress:
    defaults = dict(
        round_no=3,
        max_rounds=8,
        tool_calls=[
            ("get_event_timer", {"query": "ley-line anomaly", "count": 3}),
            ("wiki_get_page", {"title": "Hall of Monuments"}),
        ],
        pages_read=4,
    )
    return Progress(**{**defaults, **overrides})


def test_render_progress_line():
    assert render_progress(_progress()) == (
        '🔍 Researching… round 3/8 — get_event_timer("ley-line anomaly"), '
        'wiki_get_page("Hall of Monuments") · 4 pages read'
    )


def test_render_progress_no_string_arg_and_no_pages():
    out = render_progress(
        _progress(tool_calls=[("get_daily_fractals", {})], pages_read=0)
    )
    assert out == "🔍 Researching… round 3/8 — get_daily_fractals"


def test_render_progress_one_page_singular():
    assert render_progress(_progress(pages_read=1)).endswith(" · 1 page read")


def test_render_progress_caps_line_length():
    many = [("wiki_get_page", {"title": f"A rather long page title number {i}"}) for i in range(30)]
    out = render_progress(_progress(tool_calls=many))
    assert len(out) <= 200
    assert "…" in out
    assert out.endswith(" · 4 pages read")


def test_gate_messages(settings):
    assert "Slow down" in gate_message(Verdict.USER_RATE_LIMITED, settings)
    assert "server" in gate_message(Verdict.GUILD_RATE_LIMITED, settings)
    assert "budget" in gate_message(Verdict.BUDGET_EXCEEDED, settings)
    assert "unavailable" in gate_message(Verdict.UNAVAILABLE, settings)
    assert gate_message(Verdict.ALLOW, settings) == ""


def test_link_message_contains_url_and_expiry_hint():
    msg = link_message("https://gw2.example.com/link/start?state=abc")
    assert "https://gw2.example.com/link/start?state=abc" in msg
    assert "10 minutes" in msg


def test_whoami_message_variants():
    linked = whoami_message("trusted", has_key=True)
    assert "trusted" in linked
    assert "stored" in linked
    no_key = whoami_message("linked", has_key=False)
    assert "no GW2 API key" in no_key


def test_static_copy_is_nonempty_and_distinct():
    texts = {
        ALREADY_LINKED_TEXT,
        LINK_NOT_CONFIGURED,
        LINK_UNAVAILABLE,
        UNLINK_DONE,
        UNLINK_NOT_LINKED,
        WHOAMI_UNLINKED,
    }
    assert len(texts) == 6
    assert all(t.strip() for t in texts)


def test_setkey_retired_message_points_at_account_and_disclaims_processing():
    msg = setkey_retired_message("https://gw2.example.com/account")
    assert "https://gw2.example.com/account" in msg
    assert "Discord never processes" in msg
