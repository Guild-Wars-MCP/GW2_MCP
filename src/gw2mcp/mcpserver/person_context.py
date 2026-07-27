"""Per-call person identity for the in-process trusted path.

The agent's tool executor sends the person id as MCP request metadata; it is
honored ONLY by server instances constructed with trust_caller_identity=True,
which only the in-process agent factory does (spec: identity resolution).
Remote HTTP/stdio callers can send the same meta key, but their server
instances never trust it. Never derived from LLM input.

Verified accessor (fastmcp 3.4.4): a tool reads the incoming request's
metadata via `context.request_context.meta`, where `context` is either a
`Context`-annotated tool parameter or the value returned by
`fastmcp.server.dependencies.get_context()`. `meta` is `None` when the
caller sent no metadata, else an `mcp.types.RequestParams.Meta` pydantic
model (`extra="allow"`) — extra keys like `gw2mcp_person_id` land as
attributes, not dict entries, so they are read with `getattr`, not `.get`.
Task 7's tools use the same accessor.
"""

from __future__ import annotations

TRUSTED_PERSON_META_KEY = "gw2mcp_person_id"


def person_id_from_meta(meta: object, trusted: bool) -> str | None:
    """Extract the caller-supplied person id from request meta.

    trusted=False always returns None (spoof-proof for untrusted servers).
    Accepts the meta mapping already retrieved by the caller from fastmcp's
    request context; tolerates None/absent/odd shapes.
    """
    if not trusted or meta is None:
        return None
    get = getattr(meta, "get", None)
    value = get(TRUSTED_PERSON_META_KEY) if callable(get) else getattr(meta, TRUSTED_PERSON_META_KEY, None)
    return value if isinstance(value, str) and value else None
