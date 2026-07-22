import asyncio
import time

from gw2mcp.mcpserver.ratelimit import AsyncRateLimiter


async def test_serializes_to_rate():
    limiter = AsyncRateLimiter(rate_per_sec=50)  # 20ms interval, keeps test fast
    start = time.monotonic()
    await asyncio.gather(*(limiter.acquire() for _ in range(5)))
    elapsed = time.monotonic() - start
    # 5 calls at 50/s -> 4 intervals of 20ms minimum spacing
    assert elapsed >= 0.075


async def test_no_delay_when_idle():
    limiter = AsyncRateLimiter(rate_per_sec=50)
    await limiter.acquire()
    await asyncio.sleep(0.05)
    start = time.monotonic()
    await limiter.acquire()
    assert time.monotonic() - start < 0.01
