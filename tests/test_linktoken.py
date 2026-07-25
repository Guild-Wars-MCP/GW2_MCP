"""HMAC state tokens for the /link flow: round-trip, expiry, tamper, garbage."""

from __future__ import annotations

from gw2mcp.auth.linktoken import sign_state, verify_state

KEY = "test-signing-key"


def test_round_trip():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    assert verify_state(KEY, token, now=1500.0) == "123456789"


def test_expired_token_rejected():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    assert verify_state(KEY, token, now=1601.0) is None


def test_wrong_key_rejected():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    assert verify_state("other-key", token, now=1100.0) is None


def test_tampered_payload_rejected():
    token = sign_state(KEY, "123456789", now=1000.0, ttl_s=600.0)
    payload, sig = token.rsplit(".", 1)
    forged = payload[:-2] + "xx." + sig
    assert verify_state(KEY, forged, now=1100.0) is None


def test_garbage_rejected():
    assert verify_state(KEY, "", now=0.0) is None
    assert verify_state(KEY, "not-a-token", now=0.0) is None
    assert verify_state(KEY, "a.b.c.d", now=0.0) is None
