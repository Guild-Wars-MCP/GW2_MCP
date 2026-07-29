"""/account web page: browser-side GW2 API key management (spec 2026-07-25).

AuthKit login → signed session cookie → key form. The key never transits the
LLM: the agent only ever hands out the static /account URL (account_info
tool). All responses go through webutil for no-store/referrer/CSP hygiene; every
interpolated value is html.escape()d.
"""

from __future__ import annotations

import hmac
import html
import logging
import time

from cryptography.fernet import Fernet
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from starlette.requests import Request
from starlette.responses import Response

from gw2mcp.auth import persons
from gw2mcp.auth.crypto import decrypt_gw2_key, encrypt_gw2_key
from gw2mcp.auth.linktoken import sign_token, verify_token
from gw2mcp.auth.workos_link import (
    ExchangeError,
    authorize_url,
    exchange_code,
    link_configured,
)
from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver import webutil
from gw2mcp.mcpserver.deps import DepsHolder

logger = logging.getLogger(__name__)

NONCE_COOKIE = "gw2mcp_account_nonce"
SESSION_COOKIE = "gw2mcp_account_session"
FLASH_COOKIE = "gw2mcp_account_flash"
FLASH_TTL_S = 60.0

TOKENINFO_URL = "https://api.guildwars2.com/v2/tokeninfo"
GW2_PERMISSIONS = frozenset(
    {
        "account",
        "builds",
        "characters",
        "guilds",
        "inventories",
        "progression",
        "pvp",
        "wvw",
        "tradingpost",
        "unlocks",
        "wallet",
    }
)

_UNAVAILABLE = ("Service temporarily unavailable", "Please try again later.")
_EXPIRED = ("Session expired", "Open /account again to sign in.")


def account_configured(settings: Settings) -> bool:
    """False when the link flow isn't configured (no /account either). If the
    link flow IS configured but the Fernet key is missing/invalid, raise —
    never expose a login whose save step can only fail (fail-closed, same
    philosophy as build_auth)."""
    if not link_configured(settings):
        return False
    try:
        Fernet(settings.gw2_key_encryption_key.encode())
    except Exception as exc:
        raise ValueError(
            "Link settings are present but GW2_KEY_ENCRYPTION_KEY is missing or not "
            "valid Fernet material — refusing to expose /account."
        ) from exc
    return True


def _simple(title: str, body: str, status: int = 200) -> Response:
    return webutil.page(
        f"<h2>{html.escape(title)}</h2><p>{html.escape(body)}</p>", status
    )


def _session(request: Request, settings: Settings) -> dict | None:
    return verify_token(
        settings.link_signing_key,
        "account-session",
        request.cookies.get(SESSION_COOKIE, ""),
        now=time.time(),
    )


async def _tokeninfo(http, key: str) -> dict | None:
    """dict on a valid key, None on a rejected key; raises on transport
    errors or unexpected statuses. The key rides in the Authorization header
    only — never a query string (query strings land in access logs). Never
    log this request or its headers."""
    resp = await http.get(TOKENINFO_URL, headers={"Authorization": f"Bearer {key}"})
    if resp.status_code == 200:
        info = resp.json()
        return info if isinstance(info, dict) else None
    if resp.status_code in (400, 401, 403):
        return None
    raise RuntimeError(f"tokeninfo unexpected status {resp.status_code}")


def _flash_redirect(settings: Settings, msg: str) -> Response:
    resp = webutil.redirect("/account", 303)
    flash = sign_token(
        settings.link_signing_key,
        "account-flash",
        {"msg": msg},
        now=time.time(),
        ttl_s=FLASH_TTL_S,
    )
    resp.set_cookie(
        FLASH_COOKIE,
        flash,
        max_age=int(FLASH_TTL_S),
        httponly=True,
        secure=webutil.cookie_secure(settings),
        samesite="lax",
        path="/",
    )
    return resp


def _account_html(
    email: str,
    tier: str,
    key_stored: bool,
    discord_linked: bool,
    flash_msg: str | None,
    csrf: str,
) -> str:
    parts = ["<h2>Your account</h2>"]
    if flash_msg:
        parts.append(f"<p><strong>{html.escape(flash_msg)}</strong></p>")
    parts.append(f"<p>Signed in as: <strong>{html.escape(email)}</strong></p>")
    parts.append(f"<p>Tier: {html.escape(tier)}</p>")
    if discord_linked:
        parts.append("<p>Discord: linked</p>")
    else:
        parts.append(
            "<p>Discord: not linked. Linked your Discord already? Make sure you signed in "
            "here with the same account you used for /link.</p>"
        )
    parts.append(
        f"<p>GW2 API key: {'&#10003; stored' if key_stored else 'not stored'}</p>"
    )
    csrf_input = f"<input type='hidden' name='csrf' value='{html.escape(csrf)}'>"
    parts.append(
        "<form method='post' action='/account/key'>"
        f"{csrf_input}"
        "<label>New key: <input type='password' name='key' value='' autocomplete='off'></label> "
        "<button type='submit' name='action' value='save'>Save</button></form>"
    )
    parts.append(
        "<form method='post' action='/account/key'>"
        f"{csrf_input}"
        "<button type='submit' name='action' value='clear'>Clear stored key</button></form>"
    )
    parts.append(
        "<hr><form method='post' action='/account/delete'>"
        f"{csrf_input}"
        "<button type='submit'>Delete account data</button></form>"
    )
    return "".join(parts)


def register_account_routes(mcp, holder: DepsHolder) -> None:
    @mcp.custom_route("/account", methods=["GET"])
    async def account_page(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        sess = _session(request, s)
        if sess is None:
            nonce = webutil.new_nonce()
            state = sign_token(
                s.link_signing_key,
                "account",
                {"nh": webutil.nonce_hash(nonce)},
                now=time.time(),
                ttl_s=s.link_state_ttl_s,
            )
            resp = webutil.redirect(
                authorize_url(s, state, path="/account/callback"), 307
            )
            webutil.set_nonce_cookie(
                resp, NONCE_COOKIE, nonce, s, int(s.link_state_ttl_s)
            )
            return resp
        try:
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_or_create_by_workos_id(pool, sess["workos_id"])
            key_stored = await persons.has_gw2_key(pool, person.person_id)
            discord_linked = await persons.has_discord_link(pool, person.person_id)
        except Exception:
            logger.exception("account page load failed")
            return _simple(*_UNAVAILABLE, 503)
        flash = verify_token(
            s.link_signing_key,
            "account-flash",
            request.cookies.get(FLASH_COOKIE, ""),
            now=time.time(),
        )
        csrf = sign_token(
            s.link_signing_key,
            "account-csrf",
            {"jti": sess["jti"]},
            now=time.time(),
            ttl_s=s.account_session_ttl_s,
        )
        resp = webutil.page(
            _account_html(
                email=sess.get("email") or sess["workos_id"],
                tier=person.tier,
                key_stored=key_stored,
                discord_linked=discord_linked,
                flash_msg=flash.get("msg") if flash else None,
                csrf=csrf,
            )
        )
        if flash is not None:
            webutil.delete_cookie(resp, FLASH_COOKIE)
        return resp

    @mcp.custom_route("/account/callback", methods=["GET"])
    async def account_callback(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        data = verify_token(s.link_signing_key, "account", state, now=time.time())
        nonce = request.cookies.get(NONCE_COOKIE, "")
        if (
            data is None
            or not code
            or len(code) > 2048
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
                "Something went wrong", "Sign-in could not be completed.", 502
            )
        sess = sign_token(
            s.link_signing_key,
            "account-session",
            {
                "workos_id": user.id,
                "email": user.email or "",
                "jti": webutil.new_nonce(),
            },
            now=time.time(),
            ttl_s=s.account_session_ttl_s,
        )
        resp = webutil.redirect("/account", 303)
        resp.set_cookie(
            SESSION_COOKIE,
            sess,
            max_age=int(s.account_session_ttl_s),
            httponly=True,
            secure=webutil.cookie_secure(s),
            samesite="lax",
            path="/",
        )
        webutil.delete_cookie(resp, NONCE_COOKIE)
        return resp

    @mcp.custom_route("/account/key", methods=["POST"])
    async def account_key(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        if not webutil.origin_ok(request, s):
            return _simple(
                "Request rejected", "Please reload /account and try again.", 403
            )
        sess = _session(request, s)
        if sess is None:
            return _simple(*_EXPIRED, 400)
        form = await request.form()
        csrf = verify_token(
            s.link_signing_key,
            "account-csrf",
            str(form.get("csrf", "")),
            now=time.time(),
        )
        if csrf is None or csrf.get("jti") != sess["jti"]:
            return _simple(
                "Request rejected", "Please reload /account and try again.", 403
            )
        try:
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_or_create_by_workos_id(pool, sess["workos_id"])
            if str(form.get("action", "save")) == "clear":
                await persons.set_gw2_key(pool, person.person_id, None)
                deps.gw2account.invalidate_person(person.person_id)
                return _flash_redirect(s, "Stored key cleared.")
            key = str(form.get("key", "")).strip()
            if not key:
                return _simple(
                    "No key entered", "Enter a key, or use the Clear button.", 400
                )
            if len(key) > 100:
                # Same copy as a tokeninfo-rejected key — no oracle that would
                # let a caller distinguish "too long" from "invalid" and no
                # HTTP call made with an unbounded key.
                return _simple(
                    "Key rejected",
                    "That key was rejected by the GW2 API — check for typos.",
                    400,
                )
            info = await _tokeninfo(deps.http, key)
            if info is None:
                return _simple(
                    "Key rejected",
                    "That key was rejected by the GW2 API — check for typos.",
                    400,
                )
            ciphertext = encrypt_gw2_key(s.gw2_key_encryption_key, key)
            await persons.set_gw2_key(pool, person.person_id, ciphertext)
            deps.gw2account.invalidate_person(person.person_id)
            perms = sorted(GW2_PERMISSIONS.intersection(info.get("permissions", [])))
            name = str(info.get("name", ""))
            return _flash_redirect(
                s, f"Key '{name}' saved. Permissions: {', '.join(perms) or 'none'}."
            )
        except Exception:
            logger.exception("account key update failed")  # never logs the key or form
            return _simple(*_UNAVAILABLE, 503)

    @mcp.custom_route("/account/delete", methods=["POST"])
    async def account_delete(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        if not webutil.origin_ok(request, s):
            return _simple(
                "Request rejected", "Please reload /account and try again.", 403
            )
        sess = _session(request, s)
        if sess is None:
            return _simple(*_EXPIRED, 400)
        form = await request.form()
        csrf = verify_token(
            s.link_signing_key,
            "account-csrf",
            str(form.get("csrf", "")),
            now=time.time(),
        )
        if csrf is None or csrf.get("jti") != sess["jti"]:
            return _simple(
                "Request rejected", "Please reload /account and try again.", 403
            )
        if str(form.get("confirm", "")) != "yes":
            body = (
                "<h2>Delete account data?</h2>"
                "<p>This will permanently delete your stored GW2 API key, Discord "
                "link, and account record, and anonymize your question history. "
                "This cannot be undone.</p>"
                "<p>Note: operator-side run logs keep a copy of your recent "
                "questions for up to 90 days for abuse investigation and "
                "debugging; this deletion does not remove that copy.</p>"
                "<form method='post' action='/account/delete'>"
                f"<input type='hidden' name='csrf' value='{html.escape(str(form.get('csrf', '')))}'>"
                "<input type='hidden' name='confirm' value='yes'>"
                "<button type='submit'>Yes, delete everything</button></form>"
                "<p><a href='/account'>Cancel</a></p>"
            )
            return webutil.page(body)
        try:
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_by_workos_id(pool, sess["workos_id"])
            if person is not None:
                await persons.delete_person_data(pool, person.person_id)
                deps.gw2account.invalidate_person(person.person_id)
        except Exception:
            logger.exception("account deletion failed")  # never logs identifiers
            return _simple(*_UNAVAILABLE, 503)
        resp = _simple(
            "Account data deleted",
            "Your stored key, links, and account record are gone. "
            "Signing in again will create a fresh, empty account.",
        )
        webutil.delete_cookie(resp, SESSION_COOKIE)
        return resp


def register_account_tool(mcp, holder: DepsHolder) -> None:
    @mcp.tool
    async def account_info() -> dict:
        """Where and how to manage your GW2 API key for account-aware features.

        Returns the /account web page URL plus non-secret status (whether a
        key is stored, tier, Discord link). NEVER ask the user to paste an
        API key into the conversation — send them to the URL instead.
        """
        try:
            deps = await holder.get()
            s = deps.settings
            url = (
                f"{s.public_base_url.rstrip('/')}/account"
                if s.public_base_url
                else None
            )
            token = get_access_token()
            if token is None:
                return {
                    "url": url,
                    "note": (
                        "Account features require the hosted (HTTP + OAuth) server; "
                        "this local server has no per-user accounts."
                    ),
                }
            sub = (token.claims or {}).get("sub")
            if not sub:
                raise ValueError("token missing sub")
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_or_create_by_workos_id(pool, sub)
            key_stored = await persons.has_gw2_key(pool, person.person_id)
            discord_linked = await persons.has_discord_link(pool, person.person_id)
            permissions: list[str] | None = None
            if key_stored:
                ciphertext = await persons.get_gw2_key(pool, person.person_id)
                plain = (
                    decrypt_gw2_key(s.gw2_key_encryption_key, ciphertext)
                    if ciphertext
                    else None
                )
                if plain:
                    try:
                        info = await deps.gw2account.tokeninfo(person.person_id, plain)
                        permissions = sorted(info.get("permissions", []))
                    except Exception:
                        permissions = None  # reported as unknown, not fatal
        except Exception:
            logger.exception("account_info failed; failing closed")
            raise ToolError(
                "Service temporarily unavailable — please try again later."
            ) from None
        note = None
        if not discord_linked:
            note = (
                "If you already linked Discord, make sure you signed into /account "
                "with the same account you used for /link."
            )
        return {
            "url": url,
            "gw2_key_stored": key_stored,
            "gw2_key_permissions": permissions,
            "discord_linked": discord_linked,
            "tier": person.tier,
            "note": note,
        }
