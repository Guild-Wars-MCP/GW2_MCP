"""Pure rendering: chunking invariants, Sources placement, gate copy."""

from __future__ import annotations

import re

from gw2mcp.agent.adapters.discord_render import (
    DISCORD_MESSAGE_LIMIT,
    gate_message,
    render_answer_chunks,
    render_sources,
)
from gw2mcp.agent.gating import Verdict
from gw2mcp.agent.types import Citation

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


def test_gate_messages(settings):
    assert "Slow down" in gate_message(Verdict.USER_RATE_LIMITED, settings)
    assert "server" in gate_message(Verdict.GUILD_RATE_LIMITED, settings)
    assert "budget" in gate_message(Verdict.BUDGET_EXCEEDED, settings)
    assert "unavailable" in gate_message(Verdict.UNAVAILABLE, settings)
    assert gate_message(Verdict.ALLOW, settings) == ""
