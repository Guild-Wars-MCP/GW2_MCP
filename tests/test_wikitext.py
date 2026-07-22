from gw2mcp.mcpserver.wikitext import TRUNCATION_MARKER, clean_wikitext

SKILL_WIKITEXT = """\
{{Skill infobox
| description = Call down a meteor shower onto the targeted area.
| recharge = 30
| profession = elementalist
| weapon = staff
}}

'''Meteor Shower''' is an [[elementalist]] [[staff]] skill.

{{clear}}
== Notes ==
* Each meteor damages foes near its point of impact.
"""


def test_infobox_params_preserved():
    text, truncated = clean_wikitext(SKILL_WIKITEXT, 10_000)
    assert not truncated
    assert "description: Call down a meteor shower onto the targeted area." in text
    assert "recharge: 30" in text
    assert "Meteor Shower" in text
    assert "Each meteor damages foes" in text


def test_markup_and_noise_templates_stripped():
    text, _ = clean_wikitext(SKILL_WIKITEXT, 10_000)
    assert "{{" not in text
    assert "[[" not in text
    assert "'''" not in text


def test_truncation():
    text, truncated = clean_wikitext("word " * 5_000, 100)
    assert truncated
    assert text.endswith(TRUNCATION_MARKER)
    assert len(text) == 100 + len(TRUNCATION_MARKER)


COST_WIKITEXT = """\
== Acquisition ==
Total crafting cost: {{gold|1}} {{silver|50}} {{copper|25}}

The [[Mystic Forge]] recipe requires:
* 30 {{item icon|Mystic Coin}} + 5 {{item icon|Glob of Ectoplasm}}
* {{currency|20|Spirit Shard}}
* Vendor price: {{coin|10000}}
"""


def test_inline_cost_templates_rendered():
    text, _ = clean_wikitext(COST_WIKITEXT, 10_000)
    assert "1 gold" in text
    assert "50 silver" in text
    assert "25 copper" in text
    assert "30 Mystic Coin" in text
    assert "5 Glob of Ectoplasm" in text
    assert "20 Spirit Shard" in text
    assert "1g" in text  # {{coin|10000}} = exactly 1 gold
    # the old bug: values stripped, leaving dangling separators
    assert ": + +" not in text


def test_coin_template_splits_denominations():
    text, _ = clean_wikitext("Costs {{coin|410000}} or {{coin|150025}} or {{coin|96}}.", 100)
    assert "41g" in text
    assert "15g 25c" in text
    assert "96c" in text
    assert "coins" not in text  # raw-copper fallback shouldn't trigger on ints


def test_inline_templates_survive_inside_infoboxes():
    wikitext = "{{Item infobox\n| value = {{coin|296}}\n| rarity = Ascended\n}}"
    text, _ = clean_wikitext(wikitext, 10_000)
    assert "value: 2s 96c" in text


def test_currency_named_templates_rendered():
    # The real Skyscale LWS4 cost line shape: currency name IS the template name.
    text, _ = clean_wikitext(
        "Total costs: {{coin|410000}} + {{karma|5390}} + {{currency|1700|Volatile Magic}}"
        " + {{laurel|35}} + {{spirit shard|20}}",
        500,
    )
    assert "41g" in text
    assert "5390 Karma" in text
    assert "1700 Volatile Magic" in text
    assert "35 Laurel" in text
    assert "20 Spirit Shard" in text
    assert "+  +" not in text  # no empty slots


def test_non_currency_templates_still_stripped():
    text, _ = clean_wikitext(
        "Before {{clear}} middle {{sic|word}} after {{#expr: 5}} end.", 500
    )
    assert "Clear" not in text
    assert "Sic" not in text
    assert "5 " not in text
    assert "Before" in text and "middle" in text and "end." in text


def test_waypoints_kept_and_image_links_dropped():
    wikitext = (
        "Nest at {{waypoint|Mabon Waypoint}} in [[Skywatch Archipelago]].\n"
        "[[File:Skyscale nest map.jpg|150px|Nest location]]"
    )
    text, _ = clean_wikitext(wikitext, 10_000)
    assert "Mabon Waypoint" in text
    assert "Skywatch Archipelago" in text
    assert "150px" not in text
    assert "Skyscale nest map" not in text


def test_plain_text_passthrough():
    text, truncated = clean_wikitext("Just a plain sentence.", 100)
    assert text == "Just a plain sentence."
    assert not truncated
