"""Browser-route helpers: hygiene headers, nonce hashing, origin check."""

from __future__ import annotations

from starlette.requests import Request

from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver import webutil


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _request(headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request(
        {"type": "http", "method": "POST", "headers": raw, "query_string": b""}
    )


def test_page_carries_hygiene_headers():
    resp = webutil.page("<h2>hi</h2>")
    assert resp.headers["cache-control"] == "no-store"
    # same-origin, not no-referrer: no-referrer makes browsers send
    # "Origin: null" on same-origin form POSTs, which origin_ok() rejects.
    assert resp.headers["referrer-policy"] == "same-origin"
    assert (
        resp.headers["content-security-policy"]
        == "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    )
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.status_code == 200


def test_redirect_carries_hygiene_headers_and_303():
    resp = webutil.redirect("/account")
    assert resp.status_code == 303
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["location"] == "/account"


def test_nonce_hash_deterministic_and_hex():
    n = webutil.new_nonce()
    assert webutil.nonce_hash(n) == webutil.nonce_hash(n)
    assert len(webutil.nonce_hash(n)) == 64
    assert webutil.nonce_hash("a") != webutil.nonce_hash("b")


def test_cookie_secure_follows_scheme():
    assert (
        webutil.cookie_secure(_settings(public_base_url="https://gw2.example.com"))
        is True
    )
    assert (
        webutil.cookie_secure(_settings(public_base_url="http://127.0.0.1:8720"))
        is False
    )


def test_set_nonce_cookie_attributes():
    resp = webutil.page("x")
    webutil.set_nonce_cookie(
        resp,
        "gw2mcp_link_nonce",
        "NONCE",
        _settings(public_base_url="https://x.example"),
        600,
    )
    cookie = resp.headers["set-cookie"]
    assert "gw2mcp_link_nonce=NONCE" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=lax" in cookie.lower() or "samesite=lax" in cookie.lower()


def test_origin_ok():
    s = _settings(public_base_url="https://gw2.example.com")
    assert (
        webutil.origin_ok(_request({}), s) is True
    )  # no header: browser didn't send one
    assert webutil.origin_ok(_request({"origin": "https://gw2.example.com"}), s) is True
    assert (
        webutil.origin_ok(_request({"origin": "https://evil.example.com"}), s) is False
    )
    # "null" is what sandboxed iframes and data: URLs send — must stay
    # rejected. (Our own pages avoid tripping this because SECURITY_HEADERS
    # uses Referrer-Policy: same-origin, not no-referrer.)
    assert webutil.origin_ok(_request({"origin": "null"}), s) is False


def test_delete_cookie_emits_expiring_set_cookie():
    resp = webutil.page("x")
    webutil.delete_cookie(resp, "gw2mcp_link_nonce")
    cookie = resp.headers["set-cookie"]
    assert "gw2mcp_link_nonce" in cookie
    assert "path=/" in cookie.lower()
    # Verify it expires the cookie (max-age=0 or epoch expires)
    assert "max-age=0" in cookie.lower() or "expires=" in cookie.lower()


def test_set_nonce_cookie_omits_secure_on_http():
    resp = webutil.page("x")
    webutil.set_nonce_cookie(
        resp,
        "gw2mcp_link_nonce",
        "NONCE",
        _settings(public_base_url="http://127.0.0.1:8720"),
        600,
    )
    cookie = resp.headers["set-cookie"]
    assert "secure" not in cookie.lower()
