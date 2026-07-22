"""Tests for the pure event-timer schedule math (spec 2026-07-22)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gw2mcp.mcpserver.event_timer import (
    EventTimerNoMatch,
    build_day_schedule,
    next_occurrences,
)

# The moment from the bug report screenshot: 13:26 UTC-7 on 2026-07-22.
NOW = datetime(2026, 7, 22, 20, 26, tzinfo=timezone.utc)

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "event_timer_data.json").read_text()
)
EVENTS = FIXTURE["events"]


def test_day_schedule_eod_de_first_cycle():
    entries = build_day_schedule(EVENTS["eod-de"])
    # pattern: Prep 5, Jade Maw 8, Prep 32, Jade Maw 8, Prep 7, Battle 60 = 120min
    first_cycle = entries[:6]
    assert [(e.start_min, e.duration_min, e.name) for e in first_cycle] == [
        (0, 5, "Preparations"),
        (5, 8, "Jade Maw"),
        (13, 32, "Preparations"),
        (45, 8, "Jade Maw"),
        (53, 7, "Preparations"),
        (60, 60, "The Battle for the Jade Sea"),
    ]
    # 12 cycles fill the day exactly; nothing crosses midnight
    assert len(entries) == 72
    assert entries[-1].start_min + entries[-1].duration_min == 1440


def test_day_schedule_skips_gap_segments():
    entries = build_day_schedule(EVENTS["festival-lc"])
    # id-0 filler segments have empty names and must not appear
    assert all(e.name for e in entries)
    # first pattern cycle: Skiff Race at 0, then Water Balloons at 15 (10+5 gap)
    assert (entries[0].start_min, entries[0].name) == (0, "Skiff Race")
    assert (entries[1].start_min, entries[1].name) == (15, "Water Balloons")


def test_day_schedule_partial_only_zone_clips_at_midnight():
    # core-hwb: full-day partial (1530 min > 1440), empty pattern
    entries = build_day_schedule(EVENTS["core-hwb"])
    assert entries, "partial-only zone must still produce entries"
    for e in entries:
        assert e.start_min < 1440
        assert e.start_min + e.duration_min <= 1440


def test_next_occurrences_battle_for_the_jade_sea():
    result = next_occurrences(FIXTURE, "battle for the jade sea", NOW, count=3)
    assert result["data_version"] == "v5.2"
    assert result["now_utc"] == "2026-07-22T20:26:00Z"
    (match,) = result["matches"]
    assert match["zone"] == "Dragon's End"
    assert match["category"] == "End of Dragons"
    assert match["event"] == "The Battle for the Jade Sea"
    assert match["chatlink"] == "[&BKIMAAA=]"
    occ = match["occurrences"]
    # battle runs at odd UTC hours; at 20:26 the next are 21:00, 23:00, 01:00+1d
    assert [o["start_utc"] for o in occ] == [
        "2026-07-22T21:00:00Z",
        "2026-07-22T23:00:00Z",
        "2026-07-23T01:00:00Z",
    ]
    first = occ[0]
    assert first["starts_in_minutes"] == 34
    assert first["duration_minutes"] == 60
    assert first["in_progress"] is False
    assert first["start_unix"] == int(
        datetime(2026, 7, 22, 21, tzinfo=timezone.utc).timestamp()
    )


def test_in_progress_occurrence_included_first():
    now = datetime(2026, 7, 22, 21, 30, tzinfo=timezone.utc)
    result = next_occurrences(FIXTURE, "battle for the jade sea", now, count=2)
    occ = result["matches"][0]["occurrences"]
    assert occ[0]["start_utc"] == "2026-07-22T21:00:00Z"
    assert occ[0]["in_progress"] is True
    assert occ[0]["starts_in_minutes"] == -30
    # plus the next `count` future starts
    assert [o["start_utc"] for o in occ[1:]] == [
        "2026-07-22T23:00:00Z",
        "2026-07-23T01:00:00Z",
    ]


def test_zone_name_query_returns_each_distinct_event():
    result = next_occurrences(FIXTURE, "dragon's end", NOW, count=1)
    events = sorted(m["event"] for m in result["matches"])
    assert events == ["Jade Maw", "Preparations", "The Battle for the Jade Sea"]


def test_no_match_raises_with_zone_names():
    with pytest.raises(EventTimerNoMatch) as exc:
        next_occurrences(FIXTURE, "definitely not a real event", NOW, count=3)
    msg = str(exc.value)
    assert "Dragon's End" in msg
    assert "Labyrinthine Cliffs" in msg


def test_spacer_zone_is_invisible():
    # the "t" zone has empty name/category and must never match or be listed
    with pytest.raises(EventTimerNoMatch) as exc:
        next_occurrences(FIXTURE, "zzz-no-match", NOW, count=1)
    assert '""' not in str(exc.value)


def test_current_prompt_mentions_event_timer_tool():
    from gw2mcp.agent.prompts import CURRENT_SYSTEM_PROMPT

    assert "get_event_timer" in CURRENT_SYSTEM_PROMPT
    assert "<t:" in CURRENT_SYSTEM_PROMPT  # Discord timestamp markup guidance
