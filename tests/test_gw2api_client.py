import pytest
import respx

from gw2mcp.mcpserver.gw2api_client import Gw2ApiError

API = "https://api.guildwars2.com/v2"


@respx.mock
async def test_build_scoped_static_cache(gw2_client, cache):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    item_route = respx.get(f"{API}/items/19721").respond(
        json={"id": 19721, "name": "Glob of Ectoplasm", "rarity": "Rare"}
    )
    item = await gw2_client.get_item(19721)
    assert item["name"] == "Glob of Ectoplasm"
    assert ("gw2_static", "/items:19721:b155000") in cache.store

    await gw2_client.get_item(19721)
    assert item_route.call_count == 1


@respx.mock
async def test_prices_cached_short_ttl(gw2_client):
    route = respx.get(f"{API}/commerce/prices/19721").respond(
        json={"id": 19721, "buys": {"unit_price": 3500}, "sells": {"unit_price": 3600}}
    )
    prices = await gw2_client.get_item_prices(19721)
    assert prices["sells"]["unit_price"] == 3600
    await gw2_client.get_item_prices(19721)
    assert route.call_count == 1


async def test_search_by_name_populated(gw2_client):
    result = await gw2_client.search_by_name("item", "ectoplasm")
    assert result["status"] == "ok"
    assert result["matches"][0]["id"] == 19721


async def test_search_by_name_warming(gw2_client, name_index):
    name_index.populated = False
    result = await gw2_client.search_by_name("skill", "meteor")
    assert result["status"] == "index_warming"
    assert "skill" in name_index.warm_requested
    assert result["matches"][0]["name"] == "Meteor Shower"


@respx.mock
async def test_search_waypoints_populated(gw2_client):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    result = await gw2_client.search_waypoints("mabon")
    assert result["status"] == "ok"
    match = result["matches"][0]
    assert match["chat_link"] == "[&BDoBAAA=]"
    assert match["map"] == "Caledon Forest"


@respx.mock
async def test_search_waypoints_warming(gw2_client, poi_index):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    poi_index.populated = False
    result = await gw2_client.search_waypoints("mabon")
    assert result["status"] == "index_warming"
    assert poi_index.warm_requested == [155000]
    assert result["matches"][0]["name"] == "Mabon Waypoint"  # honest partial answer


@respx.mock
async def test_search_waypoints_stale_build_triggers_rewarm(gw2_client, poi_index):
    # Index built at 155000; a new game build marks it stale.
    respx.get(f"{API}/build").respond(json={"id": 155001})
    result = await gw2_client.search_waypoints("mabon")
    assert result["status"] == "index_warming"
    assert poi_index.warm_requested == [155001]
    assert result["matches"]  # stale rows still served while rebuilding


@respx.mock
async def test_search_waypoints_api_down_serves_local_index(gw2_client):
    respx.get(f"{API}/build").respond(status_code=503)
    result = await gw2_client.search_waypoints("mabon")
    assert result["status"] == "ok"
    assert result["matches"][0]["chat_link"] == "[&BDoBAAA=]"


@respx.mock
async def test_api_error_is_honest(gw2_client):
    respx.get(f"{API}/build").respond(status_code=503)
    with pytest.raises(Gw2ApiError, match="503"):
        await gw2_client.get_build_id()


@respx.mock
async def test_get_items_bulk_chunks_and_caches(gw2_client, cache):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/items", params={"ids": "1,2"}).respond(
        json=[{"id": 1, "name": "Iron Ore"}, {"id": 2, "name": "Wood Log"}]
    )
    items, exhausted = await gw2_client.get_items_bulk([1, 2, 1])
    assert items[1]["name"] == "Iron Ore" and items[2]["name"] == "Wood Log"
    assert exhausted is False
    # second call served from cache: no new /items route needed
    items2, _ = await gw2_client.get_items_bulk([1, 2])
    assert items2[1]["name"] == "Iron Ore"


@respx.mock
async def test_get_items_bulk_budget_exhausted(gw2_client):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/items").respond(json=[{"id": 1, "name": "Iron Ore"}])
    items, exhausted = await gw2_client.get_items_bulk(list(range(1, 402)), max_requests=1)
    assert exhausted is True  # 401 distinct ids need 3 chunks, only 1 allowed


@respx.mock
async def test_find_recipes_and_get_recipe(gw2_client):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/recipes/search", params={"output": "46742"}).respond(json=[7319])
    respx.get(f"{API}/recipes/7319").respond(
        json={"id": 7319, "output_item_id": 46742,
              "disciplines": ["Weaponsmith"], "min_rating": 450,
              "ingredients": [{"item_id": 19685, "count": 50}]}
    )
    assert await gw2_client.find_recipes_for_item(46742) == [7319]
    recipe = await gw2_client.get_recipe(7319)
    assert recipe["min_rating"] == 450


@respx.mock
async def test_get_catalog_and_currencies_cached_by_build(gw2_client):
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/colors", params={"ids": "all"}).respond(
        json=[{"id": 10, "name": "Sky"}]
    )
    respx.get(f"{API}/currencies", params={"ids": "all"}).respond(
        json=[{"id": 1, "name": "Coin"}]
    )
    assert (await gw2_client.get_catalog("dyes"))[0]["name"] == "Sky"
    assert (await gw2_client.get_currencies())[1]["name"] == "Coin"
    # cached: served again without hitting the route
    assert (await gw2_client.get_catalog("dyes"))[0]["name"] == "Sky"


@respx.mock
async def test_get_items_bulk_404_chunk_skipped(gw2_client):
    """404 on a chunk is skipped; returns partial results without raising."""
    respx.get(f"{API}/build").respond(json={"id": 155000})
    # First 200 items succeed
    ids_str = ",".join(map(str, range(1, 201)))
    respx.get(f"{API}/items", params={"ids": ids_str}).respond(
        json=[{"id": i, "name": f"Item {i}"} for i in range(1, 201)]
    )
    # Second chunk (unknown item) returns 404
    respx.get(f"{API}/items", params={"ids": "9999"}).respond(status_code=404)
    items, exhausted = await gw2_client.get_items_bulk(list(range(1, 201)) + [9999])
    assert len(items) == 200
    assert items[1]["name"] == "Item 1"
    assert 9999 not in items
    assert exhausted is False


@respx.mock
async def test_get_items_bulk_503_propagates(gw2_client):
    """503 (real outage) on a chunk propagates as Gw2ApiError."""
    respx.get(f"{API}/build").respond(json={"id": 155000})
    respx.get(f"{API}/items", params={"ids": "1"}).respond(status_code=503)
    with pytest.raises(Gw2ApiError, match="503"):
        await gw2_client.get_items_bulk([1])
