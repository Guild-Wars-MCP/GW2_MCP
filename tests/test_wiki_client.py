import httpx
import pytest
import respx

from gw2mcp.mcpserver.wiki_client import WikiPageNotFound, WikiUnavailable

WIKI_API = "https://wiki.guildwars2.com/api.php"

SEARCH_JSON = {
    "query": {
        "search": [
            {"title": "Meteor Shower", "snippet": 'Calls down a <span class="searchmatch">meteor</span> shower.'},
            {"title": "Meteor (effect)", "snippet": "An effect."},
        ]
    }
}

PAGE_JSON = {
    "parse": {
        "title": "Meteor Shower",
        "wikitext": {"*": "{{Skill infobox|recharge = 30}}\n'''Meteor Shower''' hits foes."},
    }
}


@respx.mock
async def test_search_cleans_and_caches(wiki_client, cache):
    route = respx.get(WIKI_API).respond(json=SEARCH_JSON)
    results = await wiki_client.search("meteor", 5)
    assert results[0]["title"] == "Meteor Shower"
    assert "<span" not in results[0]["snippet"]
    assert results[0]["url"] == "https://wiki.guildwars2.com/wiki/Meteor_Shower"

    await wiki_client.search("meteor", 5)
    assert route.call_count == 1  # second call served from cache


@respx.mock
async def test_get_page_cleans_and_caches(wiki_client):
    route = respx.get(WIKI_API).respond(json=PAGE_JSON)
    page = await wiki_client.get_page("Meteor Shower")
    assert page["title"] == "Meteor Shower"
    assert "recharge: 30" in page["text"]
    assert page["truncated"] is False

    # cache key normalizes underscores/case to one entry
    await wiki_client.get_page("meteor_shower")
    assert route.call_count == 1


@respx.mock
async def test_missing_page_raises_not_found(wiki_client):
    respx.get(WIKI_API).respond(
        json={"error": {"code": "missingtitle", "info": "The page you specified doesn't exist."}}
    )
    with pytest.raises(WikiPageNotFound):
        await wiki_client.get_page("Not A Real Page")


@respx.mock
async def test_network_error_raises_unavailable(wiki_client):
    respx.get(WIKI_API).mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(WikiUnavailable):
        await wiki_client.search("meteor")


TIMER_JSON = {
    "parse": {
        "title": "Widget:Event timer/data.json",
        "wikitext": {
            "*": '{"config": {"version": "v5.2"}, "events": {"eod-de": {"name": "Dragon\'s End"}}}'
        },
    }
}


@respx.mock
async def test_event_timer_data_parses_and_caches(wiki_client):
    route = respx.get(WIKI_API).respond(json=TIMER_JSON)
    data = await wiki_client.event_timer_data()
    assert data["config"]["version"] == "v5.2"
    assert data["events"]["eod-de"]["name"] == "Dragon's End"

    await wiki_client.event_timer_data()
    assert route.call_count == 1  # second call served from cache


@respx.mock
async def test_event_timer_data_malformed_json_raises_unavailable(wiki_client):
    bad = {"parse": {"title": "x", "wikitext": {"*": "not json {"}}}
    respx.get(WIKI_API).respond(json=bad)
    with pytest.raises(WikiUnavailable):
        await wiki_client.event_timer_data()
