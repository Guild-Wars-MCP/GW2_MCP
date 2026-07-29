"""Discord-link web flow with explicit confirmation (spec 2026-07-25).

/link/start validates the bot-minted state, binds the flow to this browser
with a nonce cookie, and bounces to WorkOS AuthKit. /link/callback exchanges
the code but WRITES NOTHING — it renders a confirmation page naming both
identities. POST /link/confirm performs the write. This closes the old
confused-deputy: the state carries the Discord id, so a victim signing in on
an attacker's URL used to attach the attacker's Discord to their person;
now they see the attacker's Discord name and can decline.
"""

from __future__ import annotations

import hmac
import html
import logging
import time

from starlette.requests import Request
from starlette.responses import Response

from gw2mcp.auth import persons
from gw2mcp.auth.linktoken import sign_token, verify_token
from gw2mcp.auth.persons import LinkOutcome
from gw2mcp.auth.workos_link import ExchangeError, authorize_url, exchange_code
from gw2mcp.mcpserver import webutil
from gw2mcp.mcpserver.deps import DepsHolder

logger = logging.getLogger(__name__)

NONCE_COOKIE = "gw2mcp_link_nonce"

_OUTCOME_PAGES = {
    LinkOutcome.LINKED: (
        "Linked!",
        "Your Discord account is now linked. You can close this tab.",
    ),
    LinkOutcome.ALREADY_LINKED: (
        "Already linked",
        "This Discord account is already linked. Use /unlink in Discord to change it.",
    ),
    LinkOutcome.PERSON_HAS_OTHER_DISCORD: (
        "Not linked",
        "That account is already linked to a different Discord user.",
    ),
}

_EXPIRED = ("Link expired", "Run /link in Discord again to get a fresh link.")


def _simple(title: str, body: str, status: int = 200) -> Response:
    return webutil.page(
        f"<h2>{html.escape(title)}</h2><p>{html.escape(body)}</p>", status
    )


def register_link_routes(mcp, holder: DepsHolder) -> None:
    @mcp.custom_route("/link/start", methods=["GET"])
    async def link_start(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        state = request.query_params.get("state", "")
        data = verify_token(s.link_signing_key, "link", state, now=time.time())
        if data is None or "discord_id" not in data or "nh" in data:
            return _simple(*_EXPIRED, 400)
        nonce = webutil.new_nonce()
        augmented = sign_token(
            s.link_signing_key,
            "link",
            {
                "discord_id": data["discord_id"],
                "name": data.get("name", ""),
                "nh": webutil.nonce_hash(nonce),
            },
            now=time.time(),
            ttl_s=s.link_state_ttl_s,
        )
        resp = webutil.redirect(authorize_url(s, augmented), 307)
        webutil.set_nonce_cookie(resp, NONCE_COOKIE, nonce, s, int(s.link_state_ttl_s))
        return resp

    @mcp.custom_route("/link/callback", methods=["GET"])
    async def link_callback(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        data = verify_token(s.link_signing_key, "link", state, now=time.time())
        nonce = request.cookies.get(NONCE_COOKIE, "")
        if (
            data is None
            or not code
            or len(code) > 2048
            or "nh" not in data
            or not nonce
            or not hmac.compare_digest(
                webutil.nonce_hash(nonce), str(data.get("nh") or "")
            )
        ):
            return _simple(*_EXPIRED, 400)
        try:
            user = await exchange_code(deps.http, s, code)
        except ExchangeError:
            logger.exception("workos code exchange failed")
            return _simple(
                "Something went wrong",
                "Sign-in could not be completed. Try /link again.",
                502,
            )
        confirm = sign_token(
            s.link_signing_key,
            "link-confirm",
            {
                "discord_id": data["discord_id"],
                "name": data.get("name", ""),
                "workos_id": user.id,
                "email": user.email or "",
                "nh": data["nh"],
            },
            now=time.time(),
            ttl_s=s.link_state_ttl_s,
        )
        name = html.escape(data.get("name", "") or "unknown")
        snowflake = html.escape(data["discord_id"])
        email = html.escape(user.email or user.id)
        return webutil.page(
            "<h2>Confirm link</h2>"
            f"<p>Link Discord account <strong>@{name}</strong> (<code>{snowflake}</code>) "
            f"to <strong>{email}</strong>?</p>"
            "<form method='post' action='/link/confirm'>"
            f"<input type='hidden' name='token' value='{html.escape(confirm)}'>"
            "<button type='submit'>Confirm</button></form>"
            "<p>If you did not start this from your own Discord account, close this tab.</p>"
        )

    @mcp.custom_route("/link/confirm", methods=["POST"])
    async def link_confirm(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        if not webutil.origin_ok(request, s):
            return _simple("Request rejected", "Please run /link again.", 403)
        form = await request.form()
        data = verify_token(
            s.link_signing_key,
            "link-confirm",
            str(form.get("token", "")),
            now=time.time(),
        )
        nonce = request.cookies.get(NONCE_COOKIE, "")
        if (
            data is None
            or not nonce
            or not hmac.compare_digest(
                webutil.nonce_hash(nonce), str(data.get("nh") or "")
            )
        ):
            return _simple(*_EXPIRED, 400)
        try:
            outcome = await persons.link_discord(
                deps.pool, data["discord_id"], data["workos_id"]
            )
        except Exception:
            logger.exception("link transaction failed")
            return _simple(
                "Something went wrong", "Could not save the link. Try /link again.", 500
            )
        title, body = _OUTCOME_PAGES[outcome]
        resp = _simple(title, body)
        webutil.delete_cookie(resp, NONCE_COOKIE)
        return resp
