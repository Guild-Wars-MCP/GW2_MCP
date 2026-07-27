"""Aggregation semantics: commodities sum, metadata-bearing entries survive."""

from __future__ import annotations

from gw2mcp.mcpserver.gw2account_shape import shape_materials, shape_slots

ITEMS = {19685: {"name": "Mithril Ingot"}, 30684: {"name": "Frostfang"}}


def test_commodities_aggregate_by_id_and_binding():
    slots = [
        None,
        {"id": 19685, "count": 250},
        {"id": 19685, "count": 100},
        {"id": 19685, "count": 5, "binding": "Account"},
    ]
    out = shape_slots(slots, ITEMS, None)
    by_key = {(e["item_id"], e.get("binding")): e["count"] for e in out["entries"]}
    assert by_key[(19685, None)] == 350
    assert by_key[(19685, "Account")] == 5
    assert out["truncated"] is False


def test_metadata_entries_preserved_individually():
    slots = [
        {"id": 30684, "count": 1, "upgrades": [24599], "binding": "Character"},
        {"id": 30684, "count": 1, "upgrades": [24555], "binding": "Character"},
    ]
    out = shape_slots(slots, ITEMS, None)
    assert len(out["entries"]) == 2
    assert out["entries"][0]["upgrades"] == [24599]


def test_name_filter_and_unresolved_names():
    slots = [{"id": 19685, "count": 1}, {"id": 99999, "count": 1}]
    out = shape_slots(slots, ITEMS, "mithril")
    assert [e["name"] for e in out["entries"]] == ["Mithril Ingot"]
    out_all = shape_slots(slots, ITEMS, None)
    assert "item 99999" in [e["name"] for e in out_all["entries"]]


def test_commodities_aggregate_by_bound_to_too():
    slots = [
        {"id": 19685, "count": 3, "binding": "Character", "bound_to": "Alice"},
        {"id": 19685, "count": 4, "binding": "Character", "bound_to": "Bob"},
    ]
    out = shape_slots(slots, ITEMS, None)
    by_bound_to = {e["bound_to"]: e for e in out["entries"]}
    assert set(by_bound_to) == {"Alice", "Bob"}
    assert by_bound_to["Alice"]["count"] == 3
    assert by_bound_to["Alice"]["binding"] == "Character"
    assert by_bound_to["Bob"]["count"] == 4
    assert by_bound_to["Bob"]["binding"] == "Character"


def test_truncation_flag():
    slots = [{"id": 1000 + i, "count": 1} for i in range(150)]
    out = shape_slots(slots, {}, None, max_entries=100)
    assert len(out["entries"]) == 100 and out["truncated"] is True


def test_materials_drop_zero_counts():
    rows = [{"id": 19685, "category": 5, "count": 0}, {"id": 19685, "category": 5, "count": 77}]
    out = shape_materials(rows, ITEMS, None)
    assert out["entries"] == [
        {"item_id": 19685, "name": "Mithril Ingot", "count": 77}
    ]
