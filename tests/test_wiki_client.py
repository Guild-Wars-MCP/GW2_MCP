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


FACT_PAGE_JSON = {
    "parse": {
        "title": "Meteor Shower",
        "wikitext": {
            "*": (
                "{{Skill infobox|recharge = 30}}\n"
                "{{skill fact|damage|weapon=staff|coefficient=1.6|game mode = pve}}\n"
                "'''Meteor Shower''' hits foes."
            )
        },
    }
}

EXPANDED_FACT_JSON = {
    "expandtemplates": {
        "wikitext": (
            ':<div class="gamemode pve"><span class="inline-icon effect">'
            "[[File:Damage.png|20pxpx|link=Damage|]]</span>&nbsp;[[Damage|Damage]]: 646 "
            '<span style="color:gray">(1.6)</span>'
            "<sup><abbr title=\"(weapon strength) * 1.6 * Power / (target's Armor)\">?</abbr></sup></div>"
        )
    }
}


@respx.mock
async def test_get_page_expands_computed_facts(wiki_client):
    respx.get(WIKI_API).respond(json=FACT_PAGE_JSON)
    respx.post(WIKI_API).respond(json=EXPANDED_FACT_JSON)
    page = await wiki_client.get_page("Meteor Shower")
    assert "Damage: 646 (1.6) [PvE]" in page["text"]
    assert "recharge: 30" in page["text"]  # infobox handling unchanged
    assert "coefficient" not in page["text"]  # raw params replaced by computed line


@respx.mock
async def test_get_page_fact_expansion_failure_degrades_to_raw_params(wiki_client):
    respx.get(WIKI_API).respond(json=FACT_PAGE_JSON)
    respx.post(WIKI_API).respond(status_code=500)
    page = await wiki_client.get_page("Meteor Shower")
    assert "coefficient: 1.6" in page["text"]  # infobox-hint fallback
    assert "646" not in page["text"]


RELATED_PAGE_JSON = {
    "parse": {
        "title": "Meteor Shower",
        "wikitext": {
            "*": (
                "{{Skill infobox|recharge = 30}}\n"
                "== Related [[trait]]s ==\n"
                "{{related traits}}\n"
            )
        },
    }
}

EXPANDED_RELATED_JSON = {
    "expandtemplates": {
        "wikitext": (
            "<nowiki/>[[SMW::off]]<nowiki/>\n"
            "<h4><span>[[File:Fire.png|35px|Fire|link=Fire]]</span> [[Fire|Fire]]</h4>\n"
            "* [[Pyromancer's Training|Pyromancer's Training]]&#32;&mdash; Your fire-weapon"
            " skills gain reduced recharge.[[SMW::on]]"
        )
    }
}


@respx.mock
async def test_get_page_expands_related_traits_list(wiki_client):
    respx.get(WIKI_API).respond(json=RELATED_PAGE_JSON)
    respx.post(WIKI_API).respond(json=EXPANDED_RELATED_JSON)
    page = await wiki_client.get_page("Meteor Shower")
    # the section is no longer a bare heading — the dynamic list is resolved
    assert "Pyromancer's Training — Your fire-weapon skills gain reduced recharge." in page["text"]
    assert "SMW" not in page["text"]
    assert "recharge: 30" in page["text"]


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
