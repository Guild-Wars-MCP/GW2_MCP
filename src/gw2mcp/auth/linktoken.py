"""HMAC-signed state tokens for the Discord /link flow.

Format: base64url(json payload).base64url(hmac-sha256). The token rides in
OAuth's own `state` parameter, serving double duty as CSRF protection and the
carrier for the Discord snowflake — no server-side session storage. Clock is
injected (`now`) so expiry is testable.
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


def sign_state(key: str, discord_user_id: str, *, now: float, ttl_s: float) -> str:
    payload = _b64e(json.dumps({"d": discord_user_id, "exp": now + ttl_s}).encode())
    return f"{payload}.{_sig(key, payload)}"


def verify_state(key: str, token: str, *, now: float) -> str | None:
    try:
        payload, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sig(key, payload)):
            return None
        data = json.loads(_b64d(payload))
        if now > float(data["exp"]):
            return None
        return str(data["d"])
    except Exception:
        return None
