"""Per-person MCP tool-call gate (auth spec 2026-07-24).

Runs only when a WorkOS token is present (HTTP transport with auth enabled);
stdio/in-memory calls carry no token and pass through untouched. Admission is
atomic: admit() takes a per-person advisory lock (ledger.PERSON_LOCK_CLASS)
before reading the aggregate count over mcp_tool_calls and inserting the new
row, all in one transaction — the same fail-closed philosophy as the Discord
AdmissionGate, but also closing the plain check-then-insert race a bare
aggregate query leaves open between concurrent calls from one person. The
7-day prune moved to the retention sweeper (Task 7, common/retention.py) —
never on the request path.
"""

from __future__ import annotations

import logging
import uuid

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware

from gw2mcp.agent.ledger import PERSON_LOCK_CLASS
from gw2mcp.auth import persons

logger = logging.getLogger(__name__)

_UNAVAILABLE = "Service temporarily unavailable — please try again later."
_RATE_LIMITED = "Rate limit exceeded — please try again later."

_COUNT_SQL = """
select count(*) as n from mcp_tool_calls
where person_id = $1 and created_at >= now() - make_interval(secs => $2)
"""


async def admit(pool, pid: uuid.UUID, tool_name: str, s) -> None:
    """Atomic count+insert under a per-person advisory lock: concurrent calls
    from one person serialize here, across processes. The 7-day prune moved to
    the retention sweeper (common/retention.py) — never on the request path."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "select pg_advisory_xact_lock($1, hashtext($2))",
                PERSON_LOCK_CLASS,
                str(pid),
            )
            row = await conn.fetchrow(_COUNT_SQL, pid, float(s.mcp_person_rate_window_s))
            if row["n"] >= s.mcp_person_rate_max:
                raise ToolError(_RATE_LIMITED)
            await conn.execute(
                "insert into mcp_tool_calls (person_id, tool) values ($1, $2)",
                pid,
                tool_name,
            )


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
            name = getattr(context.message, "name", None)
            if not isinstance(name, str) or not (0 < len(name) <= 128):
                raise ToolError(_UNAVAILABLE)  # generic; never reflect the value
            person = await persons.get_by_workos_id(pool, sub)
            if person is None:  # first call for this sub: create once
                person = await persons.get_or_create_by_workos_id(pool, sub)
            await admit(pool, uuid.UUID(person.person_id), name, s)
        except ToolError:
            raise
        except Exception:
            logger.exception("person gate failed; failing closed")
            raise ToolError(_UNAVAILABLE) from None
        return await call_next(context)
