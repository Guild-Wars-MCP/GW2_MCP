"""Shared browser-route helpers for /link and /account pages.

Every HTML/redirect response in those flows goes through page()/redirect() so
secret-adjacent pages are never cached, never leak referrers, and carry a
restrictive CSP. Nonce cookies bind an OAuth round-trip to the browser that
started it (login-CSRF defense); origin_ok is one layer of the POST CSRF
check.
"""

from __future__ import annotations

import hashlib
import secrets

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from gw2mcp.common.settings import Settings

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    # same-origin, NOT no-referrer: browsers derive the Origin header through
    # the referrer policy, so no-referrer turns same-origin form POSTs into
    # "Origin: null" and origin_ok() would reject our own /account form.
    # same-origin still sends nothing to external hosts.
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
}

_PAGE = "<html><body style='font-family:sans-serif'>{body}</body></html>"


def page(body_html: str, status: int = 200) -> HTMLResponse:
    """body_html must already be html.escape()d at every interpolation point."""
    return HTMLResponse(
        _PAGE.format(body=body_html), status_code=status, headers=SECURITY_HEADERS
    )


def redirect(url: str, status: int = 303) -> RedirectResponse:
    return RedirectResponse(url, status_code=status, headers=SECURITY_HEADERS)


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


def nonce_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def cookie_secure(settings: Settings) -> bool:
    # Secure cookies break plain-http local dev (127.0.0.1); production is https.
    return settings.public_base_url.startswith("https")


def set_nonce_cookie(
    resp: Response, name: str, nonce: str, settings: Settings, max_age: int
) -> None:
    resp.set_cookie(
        name,
        nonce,
        max_age=max_age,
        httponly=True,
        secure=cookie_secure(settings),
        samesite="lax",
        path="/",
    )


def delete_cookie(resp: Response, name: str) -> None:
    resp.delete_cookie(name, path="/")


def origin_ok(request: Request, settings: Settings) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True
    return origin.rstrip("/") == settings.public_base_url.rstrip("/")
