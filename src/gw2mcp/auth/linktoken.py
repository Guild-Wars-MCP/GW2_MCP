"""HMAC-signed, purpose-scoped tokens for browser flows (/link, /account).

Format: base64url(json payload).base64url(hmac-sha256), payload
{"p": purpose, "d": {...}, "exp": epoch}. The purpose lives INSIDE the signed
payload so tokens minted for one flow can never be replayed into another
(link state vs account session vs CSRF) — one signing key backs them all.
No server-side session storage. Clock is injected (`now`) so expiry is
testable.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sig(key: str, payload: str) -> str:
    return _b64e(hmac.new(key.encode(), payload.encode(), hashlib.sha256).digest())


def sign_token(key: str, purpose: str, data: dict, *, now: float, ttl_s: float) -> str:
    payload = _b64e(json.dumps({"p": purpose, "d": data, "exp": now + ttl_s}).encode())
    return f"{payload}.{_sig(key, payload)}"


def verify_token(key: str, purpose: str, token: str, *, now: float) -> dict | None:
    # Credible-challenge C7 (web-layer bounds): reject absurdly long tokens
    # before any HMAC work — an attacker-controlled length must never reach
    # hmac.compare_digest.
    if not token or len(token) > 4096:
        return None
    try:
        payload, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sig(key, payload)):
            return None
        obj = json.loads(_b64d(payload))
        if obj.get("p") != purpose:
            return None
        if now > float(obj["exp"]):
            return None
        data = obj["d"]
        return data if isinstance(data, dict) else None
    except Exception:
        return None
