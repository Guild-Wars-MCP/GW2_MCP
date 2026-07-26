"""Discord-link web flow, mounted on the FastMCP HTTP app (no separate service).

/link/start validates our signed state and bounces to WorkOS AuthKit;
/link/callback exchanges the code and writes persons+identities in one
transaction. Errors render plain HTML pages — the user retries /link.
"""

from __future__ import annotations

import logging
import time

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from gw2mcp.auth import persons
from gw2mcp.auth.linktoken import verify_token
from gw2mcp.auth.persons import LinkOutcome
from gw2mcp.auth.workos_link import ExchangeError, authorize_url, exchange_code
from gw2mcp.mcpserver.deps import DepsHolder

logger = logging.getLogger(__name__)

_PAGE = "<html><body style='font-family:sans-serif'><h2>{title}</h2><p>{body}</p></body></html>"

_OUTCOME_PAGES = {
    LinkOutcome.LINKED: ("Linked!", "Your Discord account is now linked. You can close this tab."),
    LinkOutcome.ALREADY_LINKED: (
        "Already linked",
        "This Discord account is already linked. Use /unlink in Discord to change it.",
    ),
    LinkOutcome.PERSON_HAS_OTHER_DISCORD: (
        "Not linked",
        "That account is already linked to a different Discord user.",
    ),
}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=title, body=body), status_code=status)


def register_link_routes(mcp, holder: DepsHolder) -> None:
    @mcp.custom_route("/link/start", methods=["GET"])
    async def link_start(request: Request) -> Response:
        deps = await holder.get()
        state = request.query_params.get("state", "")
        data = verify_token(deps.settings.link_signing_key, "link", state, now=time.time())
        if data is None or "discord_id" not in data:
            return _page("Link expired", "Run /link in Discord again to get a fresh link.", 400)
        return RedirectResponse(authorize_url(deps.settings, state))

    @mcp.custom_route("/link/callback", methods=["GET"])
    async def link_callback(request: Request) -> Response:
        deps = await holder.get()
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        data = verify_token(deps.settings.link_signing_key, "link", state, now=time.time())
        if data is None or "discord_id" not in data or not code:
            return _page("Link expired", "Run /link in Discord again to get a fresh link.", 400)
        try:
            user = await exchange_code(deps.http, deps.settings, code)
        except ExchangeError:
            logger.exception("workos code exchange failed")
            return _page("Something went wrong", "Sign-in could not be completed. Try /link again.", 502)
        try:
            outcome = await persons.link_discord(deps.pool, data["discord_id"], user.id)
        except Exception:
            logger.exception("link transaction failed")
            return _page("Something went wrong", "Could not save the link. Try /link again.", 500)
        title, body = _OUTCOME_PAGES[outcome]
        return _page(title, body)
