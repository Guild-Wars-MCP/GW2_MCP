"""Wikitext -> clean plain text via mwparserfromhell.

Chosen over action=parse HTML + strip because infobox templates arrive as
structured name/value parameters here — the stats the spec requires us to
preserve (§6.2) — whereas rendered HTML flattens them into table soup.
"""

from __future__ import annotations

import re

import mwparserfromhell

from gw2mcp.mcpserver.gamelink import encode_map_link

TRUNCATION_MARKER = "\n\n[content truncated — fetch a specific section for more]"

# Template-name fragments whose named parameters carry the stats players ask about.
_INFOBOX_HINTS = (
    "infobox",
    "recipe",
    "skill fact",
    "trait fact",
    "item stat",
    "vendor",
)


_COIN_UNITS = ("gold", "silver", "copper")
_NUMERIC_RE = re.compile(r"^[\d,]+$")

# {{map objective}} type values that get a chat code. This is the TEMPLATE's
# spelling — the API calls "point of interest" a "landmark"
# (poi_floors.LINKABLE_POI_TYPES); the two vocabularies must not be merged.
_MAP_OBJECTIVE_LINKABLE = {"waypoint", "point of interest", "poi"}

# Templates whose displayed values are COMPUTED by the wiki at render time
# (e.g. {{skill fact|damage|coefficient=1.6}} renders "Damage: 646 (1.6)" via
# the template's own weapon-strength/armor constants). The raw source only
# holds the coefficient, so WikiClient expands these server-side and splices
# the results back before cleaning; the infobox-hint fallback below still
# shows the raw params if expansion fails.
_FACT_TEMPLATES = {"skill fact", "trait fact"}

# Dynamic-list transclusions: their raw source carries NO content at all —
# the list of traits/skills only exists after server-side expansion (they
# wrap SMW {{#ask:}} queries). Dropping them leaves a bare section heading,
# which reads as "no related traits" — a silent false negative. Like fact
# templates, WikiClient expands these and splices the results back.
_LIST_TEMPLATES = {"related traits", "related skills"}

_GAMEMODE_RE = re.compile(r'class="gamemode (pve|wvw|pvp)"')
_SUP_RE = re.compile(r"<sup>.*?</sup>", re.DOTALL)
_MODE_LABELS = {"pve": "PvE", "wvw": "WvW", "pvp": "PvP"}


def _find_templates(wikitext: str, matches) -> list[str]:
    """Source text of every matching template on a page, deduped in order
    (identical templates expand identically, so one expansion serves all
    occurrences)."""
    seen: set[str] = set()
    out: list[str] = []
    for template in mwparserfromhell.parse(wikitext).filter_templates():
        if not matches(str(template.name).strip().lower()):
            continue
        source = str(template)
        if source not in seen:
            seen.add(source)
            out.append(source)
    return out


def find_fact_templates(wikitext: str) -> list[str]:
    return _find_templates(wikitext, lambda name: name in _FACT_TEMPLATES)


def _find_ask_queries(wikitext: str) -> list[str]:
    """Raw {{#ask:}} SMW queries, by balanced-brace scan. mwparserfromhell
    shatters {{#ask: [[prop::value]]...}} into text + wikilink nodes (the
    wikilinks sit inside the would-be template name), so filter_templates
    can never see these."""
    out: list[str] = []
    lowered = wikitext.lower()
    pos = 0
    while (start := lowered.find("{{#ask", pos)) != -1:
        depth, i = 0, start
        end = -1
        while i < len(wikitext) - 1:
            pair = wikitext[i : i + 2]
            if pair == "{{":
                depth += 1
                i += 2
            elif pair == "}}":
                depth -= 1
                i += 2
                if depth == 0:
                    end = i
                    break
            else:
                i += 1
        if end == -1:
            break  # unbalanced braces — malformed page, stop scanning
        out.append(wikitext[start:end])
        pos = end
    return out


def find_list_templates(wikitext: str) -> list[str]:
    """Dynamic-list content: {{related traits}}/{{related skills}}
    transclusions and raw {{#ask:}} semantic queries (trait infoboxes embed
    these in params like "improves skill"). Deduped in order."""
    found = _find_templates(wikitext, lambda name: name in _LIST_TEMPLATES)
    seen = set(found)
    for query in _find_ask_queries(wikitext):
        if query not in seen:
            seen.add(query)
            found.append(query)
    return found


def render_expanded_fact(expanded: str) -> str:
    """One expanded fact template -> a plain text line, e.g.
    "Damage: 646 (1.6) [PvE]". The expansion is definition-list wikitext with
    HTML wrappers: a gamemode div (mode is only in the CSS class — lift it
    into a visible label), an icon file link, and a <sup> formula footnote."""
    mode = _GAMEMODE_RE.search(expanded)
    code = mwparserfromhell.parse(_SUP_RE.sub("", expanded))
    for link in code.filter_wikilinks():
        if str(link.title).strip().lower().startswith(("file:", "image:")):
            try:
                code.remove(link)
            except ValueError:
                continue
    line = code.strip_code(normalize=True, collapse=True)
    line = re.sub(r"\s+", " ", line).strip().lstrip(":").strip()
    if not line:
        return ""
    return f"{line} [{_MODE_LABELS[mode.group(1)]}]" if mode else line


def render_expanded_list(expanded: str) -> str:
    """One expanded dynamic-list template -> plain text lines. The expansion
    is wikitext with SMW bookkeeping ([[SMW::off]]/[[SMW::on]] markers,
    <nowiki/> stubs), icon file links, and HTML wrappers (<h4> headings,
    icon <span>s) — strip all of that, keep headings and "* item — desc"
    bullet lines. {{#ask:|link=none}} expansions are already plain text and
    pass through unchanged."""
    lines: list[str] = []
    for raw_line in expanded.splitlines():
        # Handle bullets per line: strip_code silently eats "* " list
        # markers (they parse as list tags), so lift them off first and
        # re-attach as plain "- " hyphens, which later cleaning passes keep.
        stripped = raw_line.lstrip()
        bullet = stripped.startswith(("*", "#"))
        code = mwparserfromhell.parse(stripped.lstrip("*# ") if bullet else raw_line)
        for link in code.filter_wikilinks():
            title = str(link.title).strip().lower()
            if title.startswith(("file:", "image:", "smw::")):
                try:
                    code.remove(link)
                except ValueError:
                    continue
        line = code.strip_code(normalize=True, collapse=True)
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line:
            lines.append(f"- {line}" if bullet else line)
    return "\n".join(lines)


def splice_facts(wikitext: str, replacements: dict[str, str]) -> str:
    """Substitute fact-template sources with their rendered lines (every
    occurrence — duplicates share one expansion)."""
    for source, line in replacements.items():
        wikitext = wikitext.replace(source, line)
    return wikitext


def _titlecase(name: str) -> str:
    return " ".join(word[:1].upper() + word[1:] for word in name.split())


def _is_infobox(name: str) -> bool:
    lowered = name.strip().lower()
    return any(hint in lowered for hint in _INFOBOX_HINTS)


def _first_param(template) -> str:
    if template.has(1):
        return template.get(1).value.strip_code().strip()
    return ""


def _render_map_objective(template) -> str | None:
    """{{map objective|type|Name[|Display]|id=N}} — how area/zone pages list
    waypoints and points of interest. `id` is the official API POI id, so
    waypoint/POI entries render as "Name [&CODE=]" — a chat code players
    paste into the game to find the spot. Other types (vista, heart, ...)
    and id-less entries render name-only.
    """
    obj_type = _first_param(template).lower()
    name = template.get(2).value.strip_code().strip() if template.has(2) else ""
    if template.has(3):
        name = template.get(3).value.strip_code().strip() or name
    if not name:
        return None
    if obj_type in _MAP_OBJECTIVE_LINKABLE and template.has("id"):
        raw_id = template.get("id").value.strip_code().strip()
        if raw_id.isdigit():
            try:
                return f"{name} {encode_map_link(int(raw_id))}"
            except ValueError:
                pass  # id out of uint32 range — bad wiki data, name still useful
    return name


def _render_inline(template) -> str | None:
    """Text rendering for inline value templates.

    The wiki writes prices and entity references as icon templates —
    {{gold|2}} {{silver|50}}, {{item icon|Mystic Coin}} — which carry the
    values players ask about. Returns None for templates we don't recognize
    (those are stripped as noise by the caller).
    """
    name = str(template.name).strip().lower()
    if not name or "#" in name or ":" in name:
        return None  # parser functions ({{#if:...}}), magic words — never values
    if name in _COIN_UNITS:
        value = _first_param(template)
        return f"{value} {name}" if value else None
    if name == "coin":
        # {{coin|N}} takes a total in copper; render as split denominations
        # the way the wiki does (10000c = 1g, 100c = 1s).
        value = _first_param(template)
        if not value:
            return None
        try:
            copper = int(value.replace(",", ""))
        except ValueError:
            return f"{value} coins"
        gold, rem = divmod(copper, 10_000)
        silver, copper_rem = divmod(rem, 100)
        parts = [f"{gold}g"] if gold else []
        if silver:
            parts.append(f"{silver}s")
        if copper_rem or not parts:
            parts.append(f"{copper_rem}c")
        return " ".join(parts)
    if name.endswith(" icon") or name in ("waypoint", "poi", "vista"):
        # {{item icon|Name}}, {{skill icon|Name}}, {{waypoint|Name}}, ...
        # These inline templates carry no id, so no chat code is derivable.
        return _first_param(template) or None
    if name == "map objective":
        return _render_map_objective(template)
    if name == "currency":
        parts = [
            p.value.strip_code().strip()
            for p in template.params
            if not p.showkey and p.value.strip_code().strip()
        ]
        return " ".join(parts) or None
    # Currency-named templates: {{karma|5390}}, {{laurel|35}}, {{gem|400}}, ...
    # — the currency IS the template name, the sole argument is the amount.
    # Any unknown template with exactly one numeric positional arg fits this
    # shape; render as "amount Name".
    if len(template.params) == 1 and not template.params[0].showkey:
        value = template.params[0].value.strip_code().strip()
        if value and _NUMERIC_RE.match(value):
            return f"{value} {_titlecase(str(template.name).strip())}"
    return None


def _render_template(template) -> str:
    lines = [f"[{template.name.strip()}]"]
    for param in template.params:
        if not param.showkey:
            continue
        value = param.value.strip_code().strip()
        if value:
            lines.append(f"{param.name.strip()}: {value}")
    return "\n".join(lines) + "\n" if len(lines) > 1 else ""


def clean_wikitext(wikitext: str, max_chars: int) -> tuple[str, bool]:
    """Return (clean_text, truncated)."""
    code = mwparserfromhell.parse(wikitext)

    # Pass 1: render inline value templates (costs, item refs) to plain text,
    # recursively — they also appear nested inside infobox params and tables.
    for template in code.filter_templates():
        rendered = _render_inline(template)
        if rendered is None:
            continue
        try:
            code.replace(template, rendered)
        except ValueError:
            continue

    # Pass 2: drop image/file links entirely — strip_code would otherwise
    # render them as their caption text (e.g. a bare "150px").
    for link in code.filter_wikilinks():
        title = str(link.title).strip().lower()
        if title.startswith(("file:", "image:")):
            try:
                code.remove(link)
            except ValueError:
                continue

    # Pass 3: keep infobox params as "name: value" lines, drop other templates.
    for template in code.filter_templates(recursive=False):
        try:
            replacement = _render_template(template) if _is_infobox(str(template.name)) else ""
            code.replace(template, replacement)
        except ValueError:
            # Node already removed as part of an enclosing replacement.
            continue

    text = code.strip_code(normalize=True, collapse=True)
    # Collapse runs of blank lines left behind by stripped markup.
    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    if len(text) > max_chars:
        return text[:max_chars] + TRUNCATION_MARKER, True
    return text, False
