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
