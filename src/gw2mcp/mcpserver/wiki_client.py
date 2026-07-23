"""MediaWiki API client for wiki.guildwars2.com — pure HTTP + cache, no MCP."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.cache import CacheRepo, cached_call
from gw2mcp.mcpserver.ratelimit import AsyncRateLimiter
from gw2mcp.mcpserver.wikitext import (
    clean_wikitext,
    find_fact_templates,
    find_list_templates,
    render_expanded_fact,
    render_expanded_list,
    splice_facts,
)

_TAG_RE = re.compile(r"<[^>]+>")

# Separator between batched templates in one expandtemplates call.
# Plain text passes through template expansion verbatim, so it survives to
# split the results back apart.
_EXPAND_SEP = "\n@@GW2MCP-FACT@@\n"


class WikiError(Exception):
    """Base class for honest, model-readable wiki failures."""


class WikiPageNotFound(WikiError):
    pass


class WikiUnavailable(WikiError):
    pass


class WikiClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        cache: CacheRepo,
        limiter: AsyncRateLimiter,
        settings: Settings,
    ) -> None:
        self._http = http
        self._cache = cache
        self._limiter = limiter
        self._settings = settings

    def page_url(self, title: str) -> str:
        return self._settings.wiki_base_url + quote(title.replace(" ", "_"))

    async def _call_api(self, params: dict[str, Any], post: bool = False) -> dict[str, Any]:
        await self._limiter.acquire()
        payload = {**params, "format": "json"}
        try:
            if post:
                # expandtemplates carries whole-page batches of template text
                # — too long for a URL.
                resp = await self._http.post(self._settings.wiki_api_url, data=payload)
            else:
                resp = await self._http.get(self._settings.wiki_api_url, params=payload)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise WikiUnavailable(f"wiki unreachable: {exc}") from exc

    async def search(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        async def compute() -> list[dict[str, str]]:
            data = await self._call_api(
                {
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": limit,
                    "srprop": "snippet",
                }
            )
            return [
                {
                    "title": hit["title"],
                    "url": self.page_url(hit["title"]),
                    "snippet": _TAG_RE.sub("", hit.get("snippet", "")),
                }
                for hit in data.get("query", {}).get("search", [])
            ]

        key = f"{query.strip().lower()}:{limit}"
        return await cached_call(
            self._cache, "wiki_search", key, self._settings.wiki_search_ttl_s, compute
        )

    async def get_page(self, title: str) -> dict[str, Any]:
        async def compute() -> dict[str, Any]:
            data = await self._call_api(
                {"action": "parse", "page": title, "prop": "wikitext", "redirects": 1}
            )
            if "error" in data:
                code = data["error"].get("code", "unknown")
                if code == "missingtitle":
                    raise WikiPageNotFound(f"wiki page not found: {title!r}")
                raise WikiUnavailable(
                    f"wiki API error {code}: {data['error'].get('info', '')}"
                )
            parse = data["parse"]
            resolved_title = parse["title"]
            raw = await self._expand_dynamic(resolved_title, parse["wikitext"]["*"])
            text, truncated = clean_wikitext(raw, self._settings.wiki_page_max_chars)
            return {
                "title": resolved_title,
                "url": self.page_url(resolved_title),
                "text": text,
                "truncated": truncated,
            }

        key = title.strip().lower().replace("_", " ")
        return await cached_call(
            self._cache, "wiki_page", key, self._settings.wiki_page_ttl_s, compute
        )

    async def _expand_dynamic(self, title: str, wikitext: str) -> str:
        """Replace render-time-computed templates with the values the wiki
        itself renders. Two kinds: computed facts ({{skill fact}}/{{trait
        fact}}), whose raw source holds only coefficients, and dynamic lists
        ({{related traits}}/{{related skills}}/{{#ask:}}), whose raw source
        holds NO content at all — dropping those leaves bare section
        headings that read as "no related traits". One batched
        expandtemplates call per page (title= gives {{PAGENAME}} context);
        any failure degrades to the unexpanded source."""
        facts = find_fact_templates(wikitext)
        lists = find_list_templates(wikitext)
        sources = facts + lists
        if not sources:
            return wikitext
        try:
            data = await self._call_api(
                {
                    "action": "expandtemplates",
                    "text": _EXPAND_SEP.join(sources),
                    "prop": "wikitext",
                    "title": title,
                },
                post=True,
            )
            expanded = data["expandtemplates"]["wikitext"]
        except (WikiUnavailable, KeyError):
            return wikitext
        parts = expanded.split(_EXPAND_SEP.strip())
        if len(parts) != len(sources):
            return wikitext
        fact_set = set(facts)
        return splice_facts(
            wikitext,
            {
                source: (
                    render_expanded_fact(part)
                    if source in fact_set
                    else render_expanded_list(part)
                )
                for source, part in zip(sources, parts)
            },
        )

    async def event_timer_data(self) -> dict[str, Any]:
        """Fetch and parse Widget:Event timer/data.json (community-maintained
        schedule data for all meta events / world bosses)."""

        async def compute() -> dict[str, Any]:
            data = await self._call_api(
                {
                    "action": "parse",
                    "page": "Widget:Event timer/data.json",
                    "prop": "wikitext",
                }
            )
            if "error" in data:
                code = data["error"].get("code", "unknown")
                raise WikiUnavailable(
                    f"wiki API error {code}: {data['error'].get('info', '')}"
                )
            raw = data["parse"]["wikitext"]["*"]
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise WikiUnavailable(
                    f"event timer data.json is malformed: {exc}"
                ) from exc

        return await cached_call(
            self._cache, "wiki_timer", "data", self._settings.wiki_timer_ttl_s, compute
        )
