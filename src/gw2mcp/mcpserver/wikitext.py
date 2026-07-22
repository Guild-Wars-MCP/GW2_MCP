"""Wikitext -> clean plain text via mwparserfromhell.

Chosen over action=parse HTML + strip because infobox templates arrive as
structured name/value parameters here — the stats the spec requires us to
preserve (§6.2) — whereas rendered HTML flattens them into table soup.
"""

from __future__ import annotations

import re

import mwparserfromhell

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


def _titlecase(name: str) -> str:
    return " ".join(word[:1].upper() + word[1:] for word in name.split())


def _is_infobox(name: str) -> bool:
    lowered = name.strip().lower()
    return any(hint in lowered for hint in _INFOBOX_HINTS)


def _first_param(template) -> str:
    if template.has(1):
        return template.get(1).value.strip_code().strip()
    return ""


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
        return _first_param(template) or None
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
