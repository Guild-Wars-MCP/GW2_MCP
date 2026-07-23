-- Waypoint/landmark chat-code index (search_waypoints tool): name ->
-- {chat_link, type, map, continent}. Populated lazily by PoiIndexRepo from
-- /v2/continents/{1,2} floor data; chat_link is the API's own value, never
-- re-encoded locally (gamelink.py encodes only for wikitext, where the wiki
-- hands us a bare id). Bookkeeping reuses name_index_meta (kind = 'poi'),
-- including its previously-unused build_id column: a game-build change marks
-- the index stale and the next lookup triggers an atomic full rebuild —
-- cheap here (~180 floor requests), unlike the items/skills index.
create table if not exists poi_index (
    entity_id       bigint primary key,
    name            text not null,
    name_lower      text not null,
    poi_type        text not null,      -- 'waypoint' | 'landmark'
    chat_link       text not null,      -- verbatim from the GW2 API
    map_name        text not null,
    continent_name  text not null
);
create index if not exists poi_index_lookup_idx on poi_index (name_lower);
