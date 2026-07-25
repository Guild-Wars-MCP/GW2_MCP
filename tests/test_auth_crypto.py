"""Fernet round-trip for GW2 API keys; decrypt failure -> None, never raises."""

from __future__ import annotations

from cryptography.fernet import Fernet

from gw2mcp.auth.crypto import decrypt_gw2_key, encrypt_gw2_key


def test_round_trip():
    key = Fernet.generate_key().decode()
    ct = encrypt_gw2_key(key, "ABCD-1234-SECRET")
    assert isinstance(ct, bytes)
    assert b"ABCD-1234-SECRET" not in ct
    assert decrypt_gw2_key(key, ct) == "ABCD-1234-SECRET"


def test_wrong_key_returns_none():
    ct = encrypt_gw2_key(Fernet.generate_key().decode(), "secret")
    assert decrypt_gw2_key(Fernet.generate_key().decode(), ct) is None


def test_garbage_ciphertext_returns_none():
    key = Fernet.generate_key().decode()
    assert decrypt_gw2_key(key, b"not-fernet") is None


def test_bad_fernet_key_returns_none():
    assert decrypt_gw2_key("not-a-fernet-key", b"whatever") is None
