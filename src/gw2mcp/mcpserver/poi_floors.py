"""Pure flattening of GW2 API continent-floor JSON into indexable POI rows.

I/O-free by design (same pattern as event_timer.py): poi_index.py owns the
HTTP fetches and Postgres writes, this module owns the tree walk so it can be
unit-tested against fixture JSON.
"""

from __future__ import annotations

from typing import Iterable, NamedTuple

# The API's `type` spelling for chat-linkable POIs. NOTE: the wikitext
# {{map objective}} template spells "landmark" as "point of interest"
# (wikitext.py has its own set) — the two vocabularies must not be merged.
LINKABLE_POI_TYPES = frozenset({"waypoint", "landmark"})


class PoiRow(NamedTuple):
    entity_id: int
    name: str
    poi_type: str  # "waypoint" | "landmark"
    chat_link: str  # verbatim from the API, never re-encoded
    map_name: str
    continent_name: str


def flatten_floor(floor: dict, continent_name: str) -> list[PoiRow]:
    """Walk one floor's regions -> maps -> points_of_interest (all id-keyed
    dicts in the v2 API) into rows, keeping only named waypoint/landmark
    entries that carry a chat_link."""
    rows: list[PoiRow] = []
    for region in floor.get("regions", {}).values():
        for gmap in region.get("maps", {}).values():
            for poi in gmap.get("points_of_interest", {}).values():
                if poi.get("type") not in LINKABLE_POI_TYPES:
                    continue
                if not poi.get("name") or not poi.get("chat_link"):
                    continue
                rows.append(
                    PoiRow(
                        entity_id=poi["id"],
                        name=poi["name"],
                        poi_type=poi["type"],
                        chat_link=poi["chat_link"],
                        map_name=gmap.get("name", ""),
                        continent_name=continent_name,
                    )
                )
    return rows


def dedupe_rows(rows: Iterable[PoiRow]) -> list[PoiRow]:
    """POIs repeat across a continent's floors; first occurrence wins."""
    seen: set[int] = set()
    out: list[PoiRow] = []
    for row in rows:
        if row.entity_id in seen:
            continue
        seen.add(row.entity_id)
        out.append(row)
    return out
