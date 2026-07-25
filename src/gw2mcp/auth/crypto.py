"""App-side encryption for stored GW2 API keys (Fernet, key from settings).

A GW2 API key grants read access to account inventory/wallet/characters — it
must never appear in traces, logs, or plaintext at rest. Decrypt failure means
"no key stored": the request continues, the incident is logged loudly.
"""

from __future__ import annotations

import logging

from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)


def encrypt_gw2_key(fernet_key: str, plaintext: str) -> bytes:
    return Fernet(fernet_key.encode()).encrypt(plaintext.encode())


def decrypt_gw2_key(fernet_key: str, ciphertext: bytes) -> str | None:
    try:
        return Fernet(fernet_key.encode()).decrypt(ciphertext).decode()
    except Exception:
        logger.error("failed to decrypt stored GW2 API key; treating as absent")
        return None
