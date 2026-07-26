"""WorkOS User Management HTTP calls for the Discord link flow.

Raw httpx (no workos SDK): one GET-URL builder and one POST, contract-tested
with respx like the LLM providers. The api key is only ever used here.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from gw2mcp.common.settings import Settings

WORKOS_API = "https://api.workos.com"


class ExchangeError(Exception):
    """Code exchange failed (non-200, network error, malformed body)."""


@dataclass(frozen=True)
class WorkOSUser:
    id: str
    email: str | None


def link_configured(settings: Settings) -> bool:
    """True iff every setting the /link flow needs is present.

    Single source of truth for both sides that gate on it: the Discord
    /link command (discord_bot.py) and the FastMCP HTTP app (mcpserver/app.py).
    """
    return bool(
        settings.public_base_url
        and settings.link_signing_key
        and settings.workos_client_id
        and settings.workos_api_key
    )


def redirect_uri(settings: Settings, path: str = "/link/callback") -> str:
    return f"{settings.public_base_url.rstrip('/')}{path}"


def authorize_url(settings: Settings, state: str, path: str = "/link/callback") -> str:
    query = urlencode(
        {
            "client_id": settings.workos_client_id,
            "redirect_uri": redirect_uri(settings, path),
            "response_type": "code",
            "provider": "authkit",
            "state": state,
        }
    )
    return f"{WORKOS_API}/user_management/authorize?{query}"


async def exchange_code(http: httpx.AsyncClient, settings: Settings, code: str) -> WorkOSUser:
    try:
        response = await http.post(
            f"{WORKOS_API}/user_management/authenticate",
            json={
                "client_id": settings.workos_client_id,
                "client_secret": settings.workos_api_key,
                "grant_type": "authorization_code",
                "code": code,
            },
        )
    except httpx.HTTPError as exc:
        raise ExchangeError(f"workos authenticate request failed: {exc}") from exc
    if response.status_code != 200:
        raise ExchangeError(f"workos authenticate returned {response.status_code}")
    try:
        user = response.json()["user"]
        return WorkOSUser(id=user["id"], email=user.get("email"))
    except Exception as exc:
        raise ExchangeError("workos authenticate response missing user") from exc
