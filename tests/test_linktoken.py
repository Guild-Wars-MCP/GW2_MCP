"""Purpose-scoped HMAC tokens: round-trip, expiry, tamper, purpose confusion."""

from __future__ import annotations

import hmac

from gw2mcp.auth.linktoken import sign_token, verify_token

KEY = "test-signing-key"


def test_round_trip():
    token = sign_token(KEY, "link", {"discord_id": "123456789"}, now=1000.0, ttl_s=600.0)
    assert verify_token(KEY, "link", token, now=1500.0) == {"discord_id": "123456789"}


def test_expired_token_rejected():
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    assert verify_token(KEY, "link", token, now=1601.0) is None


def test_wrong_key_rejected():
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    assert verify_token("other-key", "link", token, now=1100.0) is None


def test_purpose_mismatch_rejected():
    """The token-confusion fix: a link state token must never verify as an
    account session (or any other purpose)."""
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    assert verify_token(KEY, "account-session", token, now=1100.0) is None
    assert verify_token(KEY, "account", token, now=1100.0) is None


def test_tampered_payload_rejected():
    token = sign_token(KEY, "link", {"discord_id": "1"}, now=1000.0, ttl_s=600.0)
    payload, sig = token.rsplit(".", 1)
    forged = payload[:-2] + "xx." + sig
    assert verify_token(KEY, "link", forged, now=1100.0) is None


def test_garbage_rejected():
    assert verify_token(KEY, "link", "", now=0.0) is None
    assert verify_token(KEY, "link", "not-a-token", now=0.0) is None
    assert verify_token(KEY, "link", "a.b.c.d", now=0.0) is None


def test_oversized_token_rejected_without_hmac_work(monkeypatch):
    """Credible-challenge C7: a token past the length bound must be rejected
    by the precheck alone, before any HMAC comparison.

    Two things a naive version of this test gets wrong, both of which would
    let it pass even with the precheck deleted:
      - a token with no "." (e.g. bare "x" * 5000) never reaches
        hmac.compare_digest at all — token.rsplit(".", 1) raises ValueError
        first, which verify_token's own `except Exception: return None`
        turns into the same observable result;
      - a monkeypatched replacement that *raises* to signal "don't call me"
        gets swallowed by that same broad `except Exception`, so the
        assertion never actually fires.
    Recording calls in a list (rather than raising) and asserting the list
    is empty sidesteps both: the token must contain a "." so rsplit
    succeeds, and a swallowed call still shows up in `calls`."""
    calls: list[tuple[object, ...]] = []

    def spy(*args, **kwargs):
        calls.append(args)
        return False

    monkeypatch.setattr(hmac, "compare_digest", spy)
    huge = "x" * 5000 + "." + "y" * 44
    assert verify_token(KEY, "link", huge, now=0.0) is None
    assert calls == []


def test_non_dict_data_rejected():
    import base64
    import hashlib
    import hmac
    import json

    payload = base64.urlsafe_b64encode(
        json.dumps({"p": "link", "d": "not-a-dict", "exp": 9999999999}).encode()
    ).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(
        hmac.new(KEY.encode(), payload.encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    assert verify_token(KEY, "link", f"{payload}.{sig}", now=0.0) is None
