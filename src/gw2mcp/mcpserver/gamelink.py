"""In-game chat-code ("game link") encoding: [&base64] strings players paste
into the GW2 chat window. Byte layout: one type byte, then the entity id as a
little-endian uint32 — verified against the wiki's own gamelink JS widget
(full type table there: item 0x02, map 0x04, skill 0x06, trait 0x07,
recipe 0x09, skin 0x0A, outfit 0x0B).

Only map links are encoded here, and only where a source hands us a bare id
(wikitext's {{map objective}} templates). The GW2 API returns ready-made
chat_link fields; those are stored verbatim, never re-derived (poi_floors.py).
"""

from __future__ import annotations

import base64

# Chat-link type byte for map locations — waypoints, landmarks/POIs, vistas:
# any /v2 continent POI id.
MAP_LINK_TYPE = 0x04

_UINT32_MAX = 0xFFFF_FFFF


def encode_map_link(poi_id: int) -> str:
    """Chat code for a map location by POI id, e.g. 314 -> "[&BDoBAAA=]"."""
    if not 0 <= poi_id <= _UINT32_MAX:
        raise ValueError(f"POI id out of uint32 range: {poi_id}")
    payload = bytes([MAP_LINK_TYPE]) + poi_id.to_bytes(4, "little")
    return f"[&{base64.b64encode(payload).decode('ascii')}]"
