"""MCP tool registration for the official GW2 API."""

from __future__ import annotations

from typing import Awaitable, TypeVar

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from gw2mcp.mcpserver.deps import DepsHolder
from gw2mcp.mcpserver.gw2api_client import Gw2ApiError

T = TypeVar("T")

MAX_NAME_CHARS = 100


async def _guard(coro: Awaitable[T]) -> T:
    try:
        return await coro
    except Gw2ApiError as exc:
        raise ToolError(str(exc)) from exc


def register_gw2api_tools(mcp: FastMCP, holder: DepsHolder) -> None:
    @mcp.tool
    async def search_items(name: str) -> dict:
        """Find GW2 item ids by (partial) item name.

        Returns {status, matches: [{id, name}]}. If status is "index_warming"
        the local name index is still being built — use the wiki instead or
        retry with a numeric id. Follow up with get_item / get_item_prices.
        """
        if len(name) > MAX_NAME_CHARS:
            raise ToolError(f"name too long (max {MAX_NAME_CHARS} characters)")
        deps = await holder.get()
        return await _guard(deps.gw2.search_by_name("item", name))

    @mcp.tool
    async def get_item(item_id: int) -> dict:
        """Fetch a GW2 item's static data (rarity, level, type, description) by id."""
        deps = await holder.get()
        return await _guard(deps.gw2.get_item(item_id))

    @mcp.tool
    async def get_item_prices(item_id: int) -> dict:
        """Fetch live Trading Post buy/sell prices for an item id.

        Prices are in coins: 10000 coins = 1 gold, 100 coins = 1 silver.
        `buys.unit_price` is the highest buy order; `sells.unit_price` is the
        lowest sell listing.
        """
        deps = await holder.get()
        return await _guard(deps.gw2.get_item_prices(item_id))

    @mcp.tool
    async def search_skills(name: str) -> dict:
        """Find GW2 skill ids by (partial) skill name. Same shape as search_items."""
        if len(name) > MAX_NAME_CHARS:
            raise ToolError(f"name too long (max {MAX_NAME_CHARS} characters)")
        deps = await holder.get()
        return await _guard(deps.gw2.search_by_name("skill", name))

    @mcp.tool
    async def get_skill(skill_id: int) -> dict:
        """Fetch a GW2 skill's data (description, facts, recharge) by id."""
        deps = await holder.get()
        return await _guard(deps.gw2.get_skill(skill_id))

    @mcp.tool
    async def search_waypoints(name: str) -> dict:
        """Find GW2 waypoint and landmark (point of interest) chat codes and
        map locations by (partial) name.

        Returns {status, matches: [{name, type, chat_link, map, continent}]}.
        `chat_link` is a copy-pasteable in-game chat code, e.g. "[&BDoBAAA=]"
        — players paste it into the chat window to locate the spot on their
        map. Always relay it verbatim when telling a player about a waypoint
        or landmark. If status is "index_warming" the local index is still
        being built or refreshed for the current game build — partial matches
        are included; retry shortly for full coverage.
        """
        if len(name) > MAX_NAME_CHARS:
            raise ToolError(f"name too long (max {MAX_NAME_CHARS} characters)")
        deps = await holder.get()
        return await _guard(deps.gw2.search_waypoints(name))

    @mcp.tool
    async def get_build_id() -> dict:
        """Fetch the current game build number (useful to note data freshness)."""
        deps = await holder.get()
        return {"build_id": await _guard(deps.gw2.get_build_id())}

    @mcp.tool
    async def get_daily_fractals() -> dict:
        """Fetch today's daily fractal achievements from the official API."""
        deps = await holder.get()
        return await _guard(deps.gw2.get_daily_fractals())

    @mcp.tool
    async def find_recipes_for_item(item_id: int) -> dict:
        """Find crafting recipe ids that PRODUCE the given item id.

        Use after search_items: item ids and recipe ids are different id
        spaces. Follow up with get_recipe for ingredients, and
        my_unlocks(kind="recipes", check_ids=[...]) to see if the user has
        learned a recipe. Empty recipe_ids means the item is not craftable.
        """
        deps = await holder.get()
        recipe_ids = await _guard(deps.gw2.find_recipes_for_item(item_id))
        return {"item_id": item_id, "recipe_ids": recipe_ids}

    @mcp.tool
    async def get_recipe(recipe_id: int) -> dict:
        """Fetch a crafting recipe by recipe id: disciplines, required
        rating, output item, and ingredients (item ids resolved to names).
        """
        deps = await holder.get()
        recipe = await _guard(deps.gw2.get_recipe(recipe_id))
        ingredient_ids = [i["item_id"] for i in recipe.get("ingredients", [])]
        wanted = ingredient_ids + [recipe.get("output_item_id")]
        items, _ = await _guard(deps.gw2.get_items_bulk([i for i in wanted if i]))
        out_id = recipe.get("output_item_id")
        return {
            "recipe_id": recipe["id"],
            "disciplines": recipe.get("disciplines", []),
            "min_rating": recipe.get("min_rating"),
            "output_item": {
                "item_id": out_id,
                "name": items.get(out_id, {}).get("name"),
                "count": recipe.get("output_item_count", 1),
            },
            "ingredients": [
                {
                    "item_id": i["item_id"],
                    "name": items.get(i["item_id"], {}).get("name"),
                    "count": i["count"],
                }
                for i in recipe.get("ingredients", [])
            ],
        }
