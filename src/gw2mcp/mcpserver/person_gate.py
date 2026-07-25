"""Per-person MCP tool-call gate (auth spec 2026-07-24).

Runs only when a WorkOS token is present (HTTP transport with auth enabled);
stdio/in-memory calls carry no token and pass through untouched. Aggregate
count over mcp_tool_calls, fail-closed on any DB problem — same philosophy
as the Discord AdmissionGate.
"""

from __future__ import annotations

import logging
import uuid

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware

from gw2mcp.auth import persons

logger = logging.getLogger(__name__)

_UNAVAILABLE = "Service temporarily unavailable — please try again later."
_RATE_LIMITED = "Rate limit exceeded — please try again later."

_COUNT_SQL = """
select count(*) as n from mcp_tool_calls
where person_id = $1 and created_at >= now() - make_interval(secs => $2)
"""


class PersonGateMiddleware(Middleware):
    def __init__(self, holder) -> None:
        self._holder = holder

    async def on_call_tool(self, context, call_next):
        token = get_access_token()
        if token is None:  # stdio / in-memory / auth disabled: local, trusted
            return await call_next(context)
        try:
            deps = await self._holder.get()
            pool = deps.pool
            if pool is None:
                raise ToolError(_UNAVAILABLE)
            sub = (token.claims or {}).get("sub")
            if not sub:
                raise ToolError(_UNAVAILABLE)
            s = deps.settings
            person = await persons.get_or_create_by_workos_id(pool, sub)
            pid = uuid.UUID(person.person_id)
            await pool.execute(
                "delete from mcp_tool_calls where created_at < now() - interval '7 days'"
            )
            row = await pool.fetchrow(_COUNT_SQL, pid, float(s.mcp_person_rate_window_s))
            if row["n"] >= s.mcp_person_rate_max:
                raise ToolError(_RATE_LIMITED)
            await pool.execute(
                "insert into mcp_tool_calls (person_id, tool) values ($1, $2)",
                pid,
                context.message.name,
            )
        except ToolError:
            raise
        except Exception:
            logger.exception("person gate failed; failing closed")
            raise ToolError(_UNAVAILABLE) from None
        return await call_next(context)
