from gw2mcp.mcpserver.wikitext import (
    TRUNCATION_MARKER,
    clean_wikitext,
    find_fact_templates,
    find_list_templates,
    render_expanded_fact,
    render_expanded_list,
    splice_facts,
)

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


def test_map_objective_waypoint_gets_chat_code():
    # Real area-page shape (Mabon Market): id is the official API POI id.
    text, _ = clean_wikitext(
        ";Waypoints\n: {{map objective|waypoint|Mabon Waypoint|id=314}}", 10_000
    )
    assert "Mabon Waypoint [&BDoBAAA=]" in text


def test_map_objective_point_of_interest_gets_chat_code():
    # The template spells "landmark" as "point of interest".
    text, _ = clean_wikitext(
        "{{map objective|point of interest|Wychmire Swamp|id=554}}", 10_000
    )
    assert "Wychmire Swamp [&BCoCAAA=]" in text


def test_map_objective_without_id_renders_name_only():
    text, _ = clean_wikitext("{{map objective|waypoint|Mabon Waypoint}}", 10_000)
    assert "Mabon Waypoint" in text
    assert "[&" not in text


def test_map_objective_non_linkable_type_renders_name_only():
    # Vistas/hearts have no usable chat code even when an id is present.
    text, _ = clean_wikitext("{{map objective|vista|Cliffside Vista|id=900}}", 10_000)
    assert "Cliffside Vista" in text
    assert "[&" not in text


def test_map_objective_display_override_and_bad_id():
    text, _ = clean_wikitext(
        "{{map objective|waypoint|Mabon Waypoint|Mabon|id=314}}\n"
        "{{map objective|waypoint|Broken Waypoint|id=99999999999}}",
        10_000,
    )
    assert "Mabon [&BDoBAAA=]" in text  # positional 3 overrides the display name
    assert "Broken Waypoint" in text  # out-of-uint32 id degrades to name-only
    assert "Broken Waypoint [&" not in text


# Real expandtemplates output shape for {{skill fact|damage|coefficient=1.6|...}}:
# dlist indent, gamemode div (mode only in the CSS class), icon file link,
# nbsp, and a <sup> formula footnote.
EXPANDED_FACT = (
    ':<div class="gamemode pve"><span class="inline-icon effect">'
    "[[File:Damage.png|20pxpx|link=Damage|]]</span>&nbsp;[[Damage|Damage]]: 646 "
    '<span style="color:gray">(1.6)</span>'
    "<sup><abbr title=\"(weapon strength) * 1.6 * Power / (target's Armor)\">?</abbr></sup></div>"
)


def test_find_fact_templates_dedupes_in_order():
    wikitext = (
        "{{skill fact|damage|coefficient=1.6}} intro {{clear}}\n"
        "{{trait fact|healing|coefficient=0.5}}\n"
        "{{skill fact|damage|coefficient=1.6}}"  # duplicate
    )
    assert find_fact_templates(wikitext) == [
        "{{skill fact|damage|coefficient=1.6}}",
        "{{trait fact|healing|coefficient=0.5}}",
    ]


def test_render_expanded_fact_sanitizes_to_labeled_line():
    assert render_expanded_fact(EXPANDED_FACT) == "Damage: 646 (1.6) [PvE]"


def test_render_expanded_fact_without_gamemode():
    assert (
        render_expanded_fact(":[[Number of Targets|Number of Targets]]: 3")
        == "Number of Targets: 3"
    )


def test_splice_facts_replaces_every_occurrence():
    wikitext = "a {{skill fact|x}} b {{skill fact|x}}"
    assert splice_facts(wikitext, {"{{skill fact|x}}": "X: 1"}) == "a X: 1 b X: 1"


# Real page shapes: skill pages carry {{related traits}} under a "Related
# traits" heading; trait infoboxes embed raw {{#ask:}} semantic queries in
# params like "improves skill" (Pyromancer's Training). Both are dynamic
# lists that only exist after server-side expansion — dropping them makes
# the cleaner silently answer "no related traits".
LIST_WIKITEXT = """\
{{Trait infobox
| description = Your fire-weapon skills gain reduced recharge.
| improves skill = Fire Attunement,{{#ask: [[Is for attunement::Fire Attunement]][[Has availability::!Historical]]|link=none|sep=,}}
}}

== Related [[trait]]s ==
{{related traits}}

== Related skills ==
{{Related skills|profession = Elementalist}}

{{clear}}
{{related traits}}
"""


def test_find_list_templates_finds_related_and_ask_deduped():
    found = find_list_templates(LIST_WIKITEXT)
    assert "{{related traits}}" in found  # duplicate appears once
    assert "{{Related skills|profession = Elementalist}}" in found
    assert [s for s in found if s.startswith("{{#ask:")]  # nested in infobox param
    assert len(found) == 3  # {{clear}} and the infobox itself are not lists


def test_find_list_templates_ignores_fact_templates():
    assert find_list_templates("{{skill fact|damage|coefficient=1.6}}") == []


# Abridged real expandtemplates output for {{related traits}} on Meteor Shower:
# nowiki stubs, SMW on/off markers, an <h4> trait-line heading with icon, and
# bullet items with icon spans and &#32;&mdash; separators.
EXPANDED_RELATED_TRAITS = (
    "<nowiki/>[[SMW::off]]<nowiki/>\n"
    "<h4><span>[[File:Fire.png|35px|Fire|link=Fire]]</span> [[Fire|Fire]]</h4>\n"
    "<nowiki/>\n"
    '* <span class="inline-icon">[[File:Pyromancer\'s Training.png|25px|link=Pyromancer\'s Training]]</span>'
    " [[Pyromancer's Training|Pyromancer's Training]]&#32;&mdash; Your [[Fire Attunement|fire]]-weapon"
    " skills gain reduced recharge.[[SMW::on]]"
)


def test_render_expanded_list_sanitizes_smw_markup():
    text = render_expanded_list(EXPANDED_RELATED_TRAITS)
    # "* " wiki bullets become "- " — plain hyphens survive the later
    # clean_wikitext pass, which strips wiki list markup.
    assert "- Pyromancer's Training — Your fire-weapon skills gain reduced recharge." in text
    assert "Fire" in text.splitlines()[0]  # h4 heading survives as its own line
    assert "SMW" not in text
    assert "35px" not in text and "File:" not in text
    assert "<" not in text  # no leftover html wrappers


def test_render_expanded_list_csv_passthrough():
    # {{#ask:|link=none|sep=,}} expands to a plain comma-separated list.
    assert (
        render_expanded_list("Fireball,Lava Font,Meteor Shower")
        == "Fireball,Lava Font,Meteor Shower"
    )


def test_spliced_list_survives_cleaning():
    spliced = splice_facts(
        LIST_WIKITEXT,
        {
            "{{related traits}}": "- Pyromancer's Training — reduced recharge.",
            "{{Related skills|profession = Elementalist}}": "- Fireball",
            "{{#ask: [[Is for attunement::Fire Attunement]][[Has availability::!Historical]]|link=none|sep=,}}": "Flame Burst,Lava Font",
        },
    )
    text, _ = clean_wikitext(spliced, 10_000)
    assert "- Pyromancer's Training — reduced recharge." in text
    assert "- Fireball" in text
    # the #ask result lands inside the infobox param and is kept as its value
    assert "improves skill: Fire Attunement,Flame Burst,Lava Font" in text


def test_plain_text_passthrough():
    text, truncated = clean_wikitext("Just a plain sentence.", 100)
    assert text == "Just a plain sentence."
    assert not truncated
