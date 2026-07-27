"""Response shaping for account inventories (spec: aggregation semantics).

Commodity stacks (no equipment metadata) aggregate by (item, binding);
metadata-bearing entries (upgrades, infusions, stats, skin, charges) are
preserved individually — merging them would misreport owned gear."""

from __future__ import annotations

from typing import Any

EQUIPMENT_METADATA_FIELDS = ("upgrades", "infusions", "stats", "skin", "charges")


def _name(items: dict[int, dict], item_id: int) -> str:
    return items.get(item_id, {}).get("name") or f"item {item_id}"


def _finish(entries: list[dict], name_filter: str | None, max_entries: int) -> dict:
    if name_filter:
        needle = name_filter.strip().lower()
        entries = [e for e in entries if needle in e["name"].lower()]
    truncated = len(entries) > max_entries
    out: dict[str, Any] = {"entries": entries[:max_entries], "truncated": truncated}
    if truncated:
        out["note"] = "Truncated — narrow with name_filter."
    return out


def shape_slots(
    slots: list[dict | None],
    items: dict[int, dict],
    name_filter: str | None,
    max_entries: int = 100,
) -> dict:
    aggregated: dict[tuple, dict] = {}
    kept: list[dict] = []
    for slot in slots:
        if not slot or not slot.get("count"):
            continue
        item_id = slot["id"]
        if any(f in slot for f in EQUIPMENT_METADATA_FIELDS):
            entry = {"item_id": item_id, "name": _name(items, item_id), "count": slot["count"]}
            for f in EQUIPMENT_METADATA_FIELDS + ("binding", "bound_to"):
                if f in slot:
                    entry[f] = slot[f]
            kept.append(entry)
            continue
        agg_key = (item_id, slot.get("binding"), slot.get("bound_to"))
        entry = aggregated.setdefault(
            agg_key,
            {"item_id": item_id, "name": _name(items, item_id), "count": 0},
        )
        if slot.get("binding") is not None:
            entry["binding"] = slot["binding"]
        if slot.get("bound_to") is not None:
            entry["bound_to"] = slot["bound_to"]
        entry["count"] += slot["count"]
    return _finish(list(aggregated.values()) + kept, name_filter, max_entries)


def shape_materials(
    rows: list[dict],
    items: dict[int, dict],
    name_filter: str | None,
    max_entries: int = 100,
) -> dict:
    entries = [
        {"item_id": r["id"], "name": _name(items, r["id"]), "count": r["count"]}
        for r in rows
        if r.get("count")
    ]
    return _finish(entries, name_filter, max_entries)
