"""tests/test_ledger.py"""
import uuid
from gw2mcp.agent import ledger


class RecordingPool:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "UPDATE 1"


async def test_settle_updates_amount_and_state():
    pool = RecordingPool()
    rid = str(uuid.uuid4())
    await ledger.settle(pool, rid, 0.0123)
    sql, args = pool.calls[0]
    assert "update budget_ledger" in sql
    assert "state = 'settled'" in sql
    assert args == (uuid.UUID(rid), 0.0123)


async def test_settle_none_cost_settles_zero():
    pool = RecordingPool()
    rid = str(uuid.uuid4())
    await ledger.settle(pool, rid, None)
    assert pool.calls[0][1][1] == 0.0


async def test_settle_swallows_db_errors():
    class BrokenPool:
        async def execute(self, *a):
            raise ConnectionError("down")

    # Settle failure must not break an answer; the reservation expires instead
    # (conservative direction: blocks spend, never uncaps it).
    await ledger.settle(BrokenPool(), str(uuid.uuid4()), 0.01)
