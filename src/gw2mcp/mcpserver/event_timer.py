"""Pure schedule math for the wiki's Widget:Event timer data.json — no I/O.

Semantics (verified against the widget JS, see spec 2026-07-22): each UTC day
is independent — `partial` plays once from 00:00 UTC, then `pattern` repeats
to fill the rest of the day; entries crossing midnight are clipped. A sequence
entry is a gap when its `r` id is missing from `segments` or the segment's
name is empty.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

MINUTES_PER_DAY = 1440
MAX_MATCHES = 8


class EventTimerNoMatch(Exception):
    """Query matched nothing; message lists valid names for model retry."""


@dataclass(frozen=True)
class DayEntry:
    start_min: int
    duration_min: int
    name: str
    chatlink: str | None


def build_day_schedule(zone: dict[str, Any]) -> list[DayEntry]:
    """Expand one zone's partial+pattern into a clipped UTC-day timeline."""
    segments = zone.get("segments", {})
    sequences = zone.get("sequences", {})
    partial = list(sequences.get("partial") or [])
    pattern = list(sequences.get("pattern") or [])

    pattern_len = sum(step["d"] for step in pattern)
    partial_len = sum(step["d"] for step in partial)
    steps = list(partial)
    if pattern_len > 0:
        remaining = MINUTES_PER_DAY - partial_len
        repeats = max(0, -(-remaining // pattern_len))  # ceil division
        steps.extend(step for _ in range(repeats) for step in pattern)

    entries: list[DayEntry] = []
    cursor = 0
    for step in steps:
        if cursor >= MINUTES_PER_DAY:
            break
        duration = min(step["d"], MINUTES_PER_DAY - cursor)
        segment = segments.get(str(step["r"]))
        name = (segment or {}).get("name", "")
        if name:
            entries.append(
                DayEntry(
                    start_min=cursor,
                    duration_min=duration,
                    name=name,
                    chatlink=(segment or {}).get("chatlink"),
                )
            )
        cursor += step["d"]
    return entries


def _visible_zones(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [z for z in data.get("events", {}).values() if z.get("name")]


def find_matches(data: dict[str, Any], query: str) -> list[tuple[dict, str]]:
    """Return (zone, event_name) pairs matching the query, deduped, capped."""
    needle = query.strip().casefold()
    matches: list[tuple[dict, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(zone: dict, event_name: str) -> None:
        key = (zone["name"], event_name)
        if key not in seen and len(matches) < MAX_MATCHES:
            seen.add(key)
            matches.append((zone, event_name))

    for zone in _visible_zones(data):
        zone_fields = (zone["name"], zone.get("link") or "", zone.get("category", ""))
        event_names = list(dict.fromkeys(e.name for e in build_day_schedule(zone)))
        if any(needle in field.casefold() for field in zone_fields if field):
            for name in event_names:
                add(zone, name)
            continue
        for name in event_names:
            segment_links = [
                seg.get("link") or ""
                for seg in zone.get("segments", {}).values()
                if seg.get("name") == name
            ]
            if needle in name.casefold() or any(
                needle in link.casefold() for link in segment_links if link
            ):
                add(zone, name)
    return matches


def next_occurrences(
    data: dict[str, Any], query: str, now: datetime, count: int = 3
) -> dict[str, Any]:
    """Compute upcoming (and in-progress) occurrences for events matching query."""
    matches = find_matches(data, query)
    if not matches:
        names = sorted(
            {z["name"] for z in _visible_zones(data)}
            | {z["category"] for z in _visible_zones(data) if z.get("category")}
        )
        raise EventTimerNoMatch(
            f"no event or zone matched {query!r}; valid zones/categories: "
            + ", ".join(names)
        )

    count = min(max(count, 1), 10)
    now = now.astimezone(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)

    out_matches = []
    for zone, event_name in matches:
        day = [e for e in build_day_schedule(zone) if e.name == event_name]
        chatlink = next((e.chatlink for e in day if e.chatlink), None)
        occurrences: list[dict[str, Any]] = []
        day_offset = 0
        # scan forward day by day; +2 days headroom covers any daily schedule
        while len(occurrences) < count + 1 and day_offset <= count * 2 + 2:
            base = midnight + timedelta(days=day_offset)
            for entry in day:
                start = base + timedelta(minutes=entry.start_min)
                end = start + timedelta(minutes=entry.duration_min)
                if end <= now:
                    continue
                occurrences.append(
                    {
                        "start_utc": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "start_unix": int(start.timestamp()),
                        "duration_minutes": entry.duration_min,
                        "starts_in_minutes": round((start - now).total_seconds() / 60),
                        "in_progress": start <= now < end,
                    }
                )
            day_offset += 1
        in_progress = [o for o in occurrences if o["in_progress"]]
        future = [o for o in occurrences if not o["in_progress"]][:count]
        out_matches.append(
            {
                "zone": zone["name"],
                "category": zone.get("category", ""),
                "event": event_name,
                "chatlink": chatlink,
                "occurrences": in_progress + future,
            }
        )

    return {
        "query": query,
        "now_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_version": data.get("config", {}).get("version", "unknown"),
        "matches": out_matches,
    }
