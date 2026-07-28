"""Grouped MCP tools over the authenticated GW2 API (per-user keys).

Identity comes from the OAuth access token (hosted HTTP clients) or the
in-process trusted request-meta path (Discord bot, gw2mcp_person_id honored
only when the server was built with trust_caller_identity=True); never from
the LLM. Auth/key/permission failures return structured dicts the agent can
relay; upstream availability failures raise ToolError (spec: error
handling)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_context

from gw2mcp.auth import persons
from gw2mcp.auth.crypto import decrypt_gw2_key
from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.deps import DepsHolder
from gw2mcp.mcpserver.gw2account_client import (
    Gw2AccountAuthError,
    Gw2AccountError,
    Gw2AccountNotFound,
    Gw2AccountPermissionError,
    Gw2AccountRateLimited,
)
from gw2mcp.mcpserver.gw2account_shape import shape_materials, shape_slots
from gw2mcp.mcpserver.person_context import person_id_from_meta

MAX_ENTRIES = 100
MAX_IDS = 50
MAX_RESOLUTION_REQUESTS = 7  # + the 1 account call = 8 upstream max (spec)
MAX_CHAR_NAME_CHARS = 50
MAX_FILTER_CHARS = 100

_ACC = frozenset({"account"})

REQUIRED_SCOPES: dict[tuple[str, str], list[frozenset[str]]] = {
    ("my_account", "overview"): [_ACC],
    ("my_account", "wallet"): [_ACC | {"wallet"}],
    ("my_storage", "bank"): [_ACC | {"inventories"}],
    ("my_storage", "materials"): [_ACC | {"inventories"}],
    ("my_storage", "shared"): [_ACC | {"inventories"}],
    ("my_characters", "list"): [_ACC | {"characters"}],
    ("my_characters", "overview"): [_ACC | {"characters"}],
    ("my_characters", "crafting"): [_ACC | {"characters"}],
    ("my_characters", "inventory"): [_ACC | {"characters", "inventories"}],
    ("my_characters", "equipment"): [
        _ACC | {"characters", "inventories"},
        _ACC | {"characters", "builds"},
    ],
    ("my_unlocks", "recipes"): [_ACC | {"unlocks"}],
    ("my_unlocks", "dyes"): [_ACC | {"unlocks"}],
    ("my_unlocks", "skins"): [_ACC | {"unlocks"}],
    ("my_unlocks", "minis"): [_ACC | {"unlocks"}],
    ("my_unlocks", "outfits"): [_ACC | {"unlocks"}],
    ("my_unlocks", "gliders"): [_ACC | {"unlocks"}],
    ("my_unlocks", "mounts"): [_ACC | {"unlocks"}],
    ("my_unlocks", "home_nodes"): [_ACC | {"progression", "unlocks"}],
    ("my_progress", "achievements"): [_ACC | {"progression"}],
    ("my_progress", "masteries"): [_ACC | {"progression"}],
    ("my_progress", "raids"): [_ACC | {"progression"}],
    ("my_progress", "dungeons"): [_ACC | {"progression"}],
    ("my_progress", "worldbosses"): [_ACC | {"progression"}],
    ("my_progress", "mapchests"): [_ACC | {"progression"}],
    ("my_progress", "wizards_vault"): [_ACC | {"progression"}],
}


UNLOCK_PATHS = {
    "recipes": "/account/recipes",
    "dyes": "/account/dyes",
    "skins": "/account/skins",
    "minis": "/account/minis",
    "outfits": "/account/outfits",
    "gliders": "/account/gliders",
    "mounts": "/account/mounts/types",
    "home_nodes": "/account/home/nodes",
}
BOUNDED_KINDS = frozenset({"dyes", "minis", "outfits", "gliders", "mounts", "home_nodes"})

PROGRESS_PATHS = {
    "masteries": "/account/masteries",
    "raids": "/account/raids",
    "dungeons": "/account/dungeons",
    "worldbosses": "/account/worldbosses",
    "mapchests": "/account/mapchests",
}


def missing_scopes(
    required: list[frozenset[str]], granted: frozenset[str]
) -> list[str]:
    """[] when any alternative is satisfied; else the smallest gap."""
    if any(req <= granted for req in required):
        return []
    best = min(required, key=lambda req: len(req - granted))
    return sorted(best - granted)


@dataclass
class AccountCtx:
    person_id: str
    key: str
    permissions: frozenset[str] | None  # None: tokeninfo unavailable, precheck skipped


def _account_action(settings: Settings, msg: str) -> str:
    base = settings.public_base_url.rstrip("/") if settings.public_base_url else ""
    url = f"{base}/account" if base else "the /account page"
    return f"{msg} at {url}. Never ask the user to paste the key into chat."


_NO_IDENTITY = {
    "account_access": False,
    "note": (
        "No user identity available on this connection — account features "
        "need the hosted (OAuth) server or the Discord bot."
    ),
}


async def _person_id(deps) -> str | None:
    token = get_access_token()
    if token is not None:
        sub = (token.claims or {}).get("sub")
        if not sub or deps.pool is None:
            return None
        person = await persons.get_or_create_by_workos_id(deps.pool, sub)
        return person.person_id
    # Trusted in-process path (Task 6 fallback): person_id rides as MCP
    # request metadata, honored only when this server instance was built
    # with trust_caller_identity=True (build_client_factory's in-memory
    # branch only — never HTTP/stdio). get_context() raises RuntimeError
    # when there is no active MCP request (e.g. unit tests calling
    # _resolve_account directly) — that's not an OAuth-vs-trusted-path
    # ambiguity, just "no identity available," so fall through to None.
    try:
        ctx = get_context()
    except RuntimeError:
        return None
    meta = ctx.request_context.meta if ctx.request_context else None
    trusted = bool(getattr(ctx.fastmcp, "_gw2mcp_trust_caller_identity", False))
    return person_id_from_meta(meta, trusted)


async def _resolve_account(deps, tool: str, section: str) -> AccountCtx | dict:
    person_id = await _person_id(deps)
    if person_id is None or deps.pool is None:
        return dict(_NO_IDENTITY)
    ciphertext = await persons.get_gw2_key(deps.pool, person_id)
    key = (
        decrypt_gw2_key(deps.settings.gw2_key_encryption_key, ciphertext)
        if ciphertext
        else None
    )
    if key is None:
        return {
            "gw2_key_stored": False,
            "action": _account_action(
                deps.settings, "Ask the user to store a GW2 API key"
            ),
        }
    try:
        info = await deps.gw2account.tokeninfo(person_id, key)
        granted: frozenset[str] | None = frozenset(info.get("permissions", []))
    except Gw2AccountAuthError:
        return {
            "gw2_key_invalid": True,
            "action": _account_action(
                deps.settings, "The stored GW2 API key was rejected — save a fresh key"
            ),
        }
    except Gw2AccountError:
        granted = None  # precheck skipped; the 403 fallback in _fetch covers us
    if granted is not None:
        missing = missing_scopes(REQUIRED_SCOPES[(tool, section)], granted)
        if missing:
            return {
                "missing_permissions": missing,
                "action": _account_action(
                    deps.settings,
                    "The stored key lacks permission(s) "
                    f"{', '.join(missing)} — save a key with them enabled",
                ),
            }
    return AccountCtx(person_id=person_id, key=key, permissions=granted)


async def _fetch(deps, ctx: AccountCtx, path: str, **params: Any):
    """Authenticated GET returning (data, refusal_dict). Gw2AccountNotFound
    propagates (my_characters turns it into a name-suggestion result)."""
    try:
        return await deps.gw2account.get(ctx.person_id, ctx.key, path, **params), None
    except Gw2AccountAuthError:
        return None, {
            "gw2_key_invalid": True,
            "action": _account_action(
                deps.settings, "The stored GW2 API key was rejected — save a fresh key"
            ),
        }
    except Gw2AccountPermissionError as exc:
        deps.gw2account.invalidate_tokeninfo(ctx.person_id)
        return None, {
            "missing_permissions": None,
            "detail": exc.text or "the key lacks a required permission",
            "action": _account_action(
                deps.settings, "Save a key with the required permissions enabled"
            ),
        }
    except Gw2AccountNotFound:
        raise
    except Gw2AccountRateLimited as exc:
        raise ToolError(
            f"GW2 API rate limit — try again in {int(exc.retry_after_s)} seconds."
        ) from exc
    except Gw2AccountError as exc:
        raise ToolError(f"GW2 API unavailable — {exc}") from exc


def register_gw2account_tools(mcp: FastMCP, holder: DepsHolder) -> None:
    """Account tools land in Tasks 8-12; each task appends one @mcp.tool here."""

    @mcp.tool
    async def my_account(section: str) -> dict:
        """The user's own GW2 account data (requires their stored API key).

        section="overview": account name, world, access, ranks.
        section="wallet": currency balances with names (coins: 10000 = 1 gold).
        If the result contains an "action" field, relay it to the user —
        it explains how to set up or fix their API key.
        """
        if section not in ("overview", "wallet"):
            raise ToolError('section must be "overview" or "wallet"')
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_account", section)
        if isinstance(ctx, dict):
            return ctx
        if section == "overview":
            data, refusal = await _fetch(deps, ctx, "/account")
            if refusal:
                return refusal
            data.pop("id", None)
            return data
        data, refusal = await _fetch(deps, ctx, "/account/wallet")
        if refusal:
            return refusal
        currencies = await deps.gw2.get_currencies()
        return {
            "wallet": [
                {
                    "currency": currencies.get(row["id"], {}).get("name", f"currency {row['id']}"),
                    "value": row["value"],
                }
                for row in data
            ]
        }

    @mcp.tool
    async def my_storage(section: str, name_filter: str | None = None) -> dict:
        """The user's account-wide storage: bank, material storage, or shared
        inventory slots (requires their stored API key).

        Item stacks come back aggregated with names resolved; pass
        name_filter (substring) to narrow — responses cap at 100 entries.
        If the result contains an "action" field, relay it to the user.
        """
        paths = {
            "bank": "/account/bank",
            "materials": "/account/materials",
            "shared": "/account/inventory",
        }
        if section not in paths:
            raise ToolError('section must be "bank", "materials" or "shared"')
        if name_filter is not None and len(name_filter) > MAX_FILTER_CHARS:
            raise ToolError(f"name_filter too long (max {MAX_FILTER_CHARS} characters)")
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_storage", section)
        if isinstance(ctx, dict):
            return ctx
        data, refusal = await _fetch(deps, ctx, paths[section])
        if refusal:
            return refusal
        rows = [r for r in data if r]
        ids = [r["id"] for r in rows if r.get("count")]
        items, exhausted = await deps.gw2.get_items_bulk(
            ids, max_requests=MAX_RESOLUTION_REQUESTS
        )
        if section == "materials":
            out = shape_materials(rows, items, name_filter, MAX_ENTRIES)
        else:
            out = shape_slots(data, items, name_filter, MAX_ENTRIES)
        if exhausted:
            out["note"] = (
                out.get("note", "")
                + " Some item names unresolved (request budget) — ids shown raw."
            ).strip()
        return out

    @mcp.tool
    async def my_characters(
        section: str = "list", name: str | None = None, name_filter: str | None = None
    ) -> dict:
        """The user's characters (requires their stored API key).

        section="list" (no name needed): character names.
        With name: "overview" (core stats), "inventory" (bag contents,
        aggregated, name_filter supported), "equipment" (worn gear with
        upgrades/stats preserved), "crafting" (disciplines + ratings).
        If the result contains an "action" field, relay it to the user.
        """
        sections = ("list", "overview", "inventory", "equipment", "crafting")
        if section not in sections:
            raise ToolError(f"section must be one of {sections}")
        if section != "list" and not name:
            raise ToolError(f'section "{section}" requires a character name')
        if name is not None and len(name) > MAX_CHAR_NAME_CHARS:
            raise ToolError(f"name too long (max {MAX_CHAR_NAME_CHARS} characters)")
        if name_filter is not None and len(name_filter) > MAX_FILTER_CHARS:
            raise ToolError(f"name_filter too long (max {MAX_FILTER_CHARS} characters)")
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_characters", section)
        if isinstance(ctx, dict):
            return ctx
        if section == "list":
            data, refusal = await _fetch(deps, ctx, "/characters")
            return refusal or {"characters": data}
        sub = {
            "overview": "core",
            "inventory": "inventory",
            "equipment": "equipment",
            "crafting": "crafting",
        }[section]
        try:
            data, refusal = await _fetch(
                deps, ctx, f"/characters/{quote(name, safe='')}/{sub}"
            )
        except Gw2AccountNotFound:
            names, refusal = await _fetch(deps, ctx, "/characters")
            return refusal or {
                "error": f"No character named {name!r} on this account.",
                "characters": names,
            }
        if refusal:
            return refusal
        if section == "overview":
            return {"character": data}
        if section == "crafting":
            return {"crafting": data.get("crafting", [])}
        if section == "inventory":
            slots = [
                slot
                for bag in data.get("bags") or []
                if bag
                for slot in bag.get("inventory", [])
            ]
            ids = [s["id"] for s in slots if s]
            items, exhausted = await deps.gw2.get_items_bulk(
                ids, max_requests=MAX_RESOLUTION_REQUESTS
            )
            out = shape_slots(slots, items, name_filter, MAX_ENTRIES)
            if exhausted:
                out["note"] = (
                    out.get("note", "")
                    + " Some item names unresolved (request budget)."
                ).strip()
            return out
        # equipment: preserve slot + metadata, resolve names
        gear = data.get("equipment", [])
        ids = [g["id"] for g in gear]
        items, _ = await deps.gw2.get_items_bulk(ids, max_requests=MAX_RESOLUTION_REQUESTS)
        return {
            "equipment": [
                {
                    "slot": g.get("slot") or g.get("location"),
                    "item_id": g["id"],
                    "name": items.get(g["id"], {}).get("name") or f"item {g['id']}",
                    **{
                        f: g[f]
                        for f in ("upgrades", "infusions", "stats", "skin", "binding", "tabs")
                        if f in g
                    },
                }
                for g in gear
            ]
        }

    @mcp.tool
    async def my_unlocks(
        kind: str,
        name_filter: str | None = None,
        check_ids: list[int | str] | None = None,
        list_missing: bool = False,
    ) -> dict:
        """The user's unlocks (requires their stored API key). kinds: recipes,
        dyes, skins, minis, outfits, gliders, mounts, home_nodes.

        Default: unlocked count only. check_ids (max 50): membership test —
        the way to answer "does the user know recipe X / own skin Y?" (mounts
        and home_nodes use string ids). list_missing=true: locked entries
        with names — only for dyes/minis/outfits/gliders/mounts/home_nodes.
        If the result contains an "action" field, relay it to the user.
        """
        if kind not in UNLOCK_PATHS:
            raise ToolError(f"kind must be one of {sorted(UNLOCK_PATHS)}")
        if check_ids is not None and len(check_ids) > MAX_IDS:
            raise ToolError(f"check_ids accepts at most {MAX_IDS} ids")
        if name_filter is not None and len(name_filter) > MAX_FILTER_CHARS:
            raise ToolError(f"name_filter too long (max {MAX_FILTER_CHARS} characters)")
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_unlocks", kind)
        if isinstance(ctx, dict):
            return ctx
        # Check before fetching unlocked data: an unsupported kind can't
        # honor list_missing/name_filter regardless of what's unlocked, so
        # there's no need to hit the (potentially large) /account/<kind>
        # endpoint just to discard the result. check_ids always wins over
        # an incompatible list_missing/name_filter (matches the brief's
        # original control flow, where check_ids is checked first).
        if check_ids is None and (list_missing or name_filter) and kind not in BOUNDED_KINDS:
            return {
                "kind": kind,
                "error": (
                    f"list_missing/name_filter is not supported for {kind} "
                    "(catalog too large) — use check_ids instead."
                ),
            }
        data, refusal = await _fetch(deps, ctx, UNLOCK_PATHS[kind])
        if refusal:
            return refusal
        unlocked = set(data)
        if check_ids is not None:
            return {
                "kind": kind,
                "results": {str(i): i in unlocked for i in check_ids},
            }
        if list_missing or name_filter:
            catalog = await deps.gw2.get_catalog(kind)

            def entry(c: dict | str) -> dict:
                if isinstance(c, str):
                    return {"id": c, "name": c}
                return {"id": c["id"], "name": c.get("name", str(c["id"]))}

            rows = [entry(c) for c in catalog]
            if name_filter:
                needle = name_filter.strip().lower()
                rows = [r for r in rows if needle in r["name"].lower()]
            out: dict = {"kind": kind, "unlocked_count": len(unlocked)}
            if list_missing:
                missing = [r for r in rows if r["id"] not in unlocked]
                out["missing"] = missing[:MAX_ENTRIES]
                out["truncated"] = len(missing) > MAX_ENTRIES
            else:
                owned = [r for r in rows if r["id"] in unlocked]
                out["unlocked"] = owned[:MAX_ENTRIES]
                out["truncated"] = len(owned) > MAX_ENTRIES
            return out
        supports = (
            f"{kind} does not support list_missing"
            if kind not in BOUNDED_KINDS
            else "pass list_missing=true for locked entries"
        )
        return {
            "kind": kind,
            "unlocked_count": len(unlocked),
            "note": f"Pass check_ids to test specific ids; {supports}.",
        }

    @mcp.tool
    async def my_progress(
        kind: str, achievement_ids: list[int] | None = None
    ) -> dict:
        """The user's progression (requires their stored API key). kinds:
        achievements (requires achievement_ids, max 50 — find ids via the
        wiki or public tools first), masteries, raids, dungeons, worldbosses,
        mapchests, wizards_vault. raids/dungeons/worldbosses/mapchests list
        the encounters/chests cleared since their last reset. Note: the GW2
        API has no per-map/world completion percentage — use achievements.
        If the result contains an "action" field, relay it to the user.
        """
        kinds = set(PROGRESS_PATHS) | {"achievements", "wizards_vault"}
        if kind not in kinds:
            raise ToolError(f"kind must be one of {sorted(kinds)}")
        deps = await holder.get()
        ctx = await _resolve_account(deps, "my_progress", kind)
        if isinstance(ctx, dict):
            return ctx
        if kind == "achievements":
            if not achievement_ids:
                raise ToolError(
                    "kind=achievements requires achievement_ids (the full "
                    "account list is thousands of entries)"
                )
            if len(achievement_ids) > MAX_IDS:
                raise ToolError(f"achievement_ids accepts at most {MAX_IDS} ids")
            data, refusal = await _fetch(
                deps,
                ctx,
                "/account/achievements",
                ids=",".join(map(str, achievement_ids)),
            )
            if refusal:
                return refusal
            names, _ = await deps.gw2.get_achievements_bulk(
                achievement_ids, max_requests=MAX_RESOLUTION_REQUESTS
            )
            return {
                "achievements": [
                    {
                        "id": row["id"],
                        "name": names.get(row["id"], {}).get("name"),
                        **{
                            f: row[f]
                            for f in ("current", "max", "done", "repeated", "bits")
                            if f in row
                        },
                    }
                    for row in data
                ]
            }
        if kind == "wizards_vault":
            daily, refusal = await _fetch(deps, ctx, "/account/wizardsvault/daily")
            if refusal:
                return refusal
            weekly, refusal = await _fetch(deps, ctx, "/account/wizardsvault/weekly")
            return refusal or {"daily": daily, "weekly": weekly}
        data, refusal = await _fetch(deps, ctx, PROGRESS_PATHS[kind])
        if refusal:
            return refusal
        if kind in ("raids", "dungeons", "worldbosses", "mapchests"):
            return {"kind": kind, "cleared": data}
        return {"kind": kind, "data": data}
