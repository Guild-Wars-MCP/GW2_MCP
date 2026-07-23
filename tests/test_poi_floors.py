from gw2mcp.mcpserver.poi_floors import PoiRow, dedupe_rows, flatten_floor

# Real /v2/continents/{c}/floors/{f} shape: id-keyed dicts at every level.
FLOOR = {
    "id": 1,
    "regions": {
        "4": {
            "name": "Maguuma Jungle",
            "maps": {
                "34": {
                    "name": "Caledon Forest",
                    "points_of_interest": {
                        "314": {
                            "id": 314,
                            "name": "Mabon Waypoint",
                            "type": "waypoint",
                            "chat_link": "[&BDoBAAA=]",
                        },
                        "554": {
                            "id": 554,
                            "name": "Wychmire Swamp",
                            "type": "landmark",
                            "chat_link": "[&BCoCAAA=]",
                        },
                        "900": {
                            "id": 900,
                            "name": "",  # unnamed vista-style entry
                            "type": "vista",
                            "chat_link": "[&BIQDAAA=]",
                        },
                        "901": {
                            "id": 901,
                            "name": "Some Unlock",
                            "type": "unlock",
                            "chat_link": "[&BIUDAAA=]",
                        },
                        "902": {
                            "id": 902,
                            "name": "Linkless Waypoint",
                            "type": "waypoint",
                            # no chat_link -> skipped defensively
                        },
                    },
                }
            },
        }
    },
}


def test_flatten_keeps_only_named_linkable_pois():
    rows = flatten_floor(FLOOR, "Tyria")
    assert {(r.entity_id, r.poi_type) for r in rows} == {(314, "waypoint"), (554, "landmark")}
    wp = next(r for r in rows if r.entity_id == 314)
    assert wp.name == "Mabon Waypoint"
    assert wp.chat_link == "[&BDoBAAA=]"
    assert wp.map_name == "Caledon Forest"
    assert wp.continent_name == "Tyria"


def test_flatten_empty_floor():
    assert flatten_floor({"id": 5}, "Tyria") == []


def test_dedupe_first_occurrence_wins():
    a = PoiRow(314, "Mabon Waypoint", "waypoint", "[&BDoBAAA=]", "Floor 1 Map", "Tyria")
    b = PoiRow(314, "Mabon Waypoint", "waypoint", "[&BDoBAAA=]", "Floor 3 Map", "Tyria")
    c = PoiRow(554, "Wychmire Swamp", "landmark", "[&BCoCAAA=]", "Caledon Forest", "Tyria")
    deduped = dedupe_rows([a, b, c])
    assert deduped == [a, c]
