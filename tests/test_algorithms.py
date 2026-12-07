import asyncio
import os

import pytest
import redis.asyncio as aioredis

from gateway.algorithms import SlidingWindow, TokenBucket


@pytest.fixture()
def redis_client():
    # conftest has already started Redis and put its URL in the environment
    return aioredis.from_url(os.environ["REDIS_URL"])


async def _fresh(client):
    await client.flushdb()


def test_token_bucket_allows_burst_then_blocks(redis_client):
    async def run():
        await _fresh(redis_client)
        bucket = TokenBucket(redis_client)
        results = [await bucket.check("t:burst", limit=5, window_seconds=3600) for _ in range(8)]
        await redis_client.aclose()
        return results

    results = asyncio.run(run())
    assert [r.allowed for r in results] == [True] * 5 + [False] * 3
    assert results[0].remaining == 4
    assert results[-1].retry_after_ms > 0


def test_token_bucket_refills_over_time(redis_client):
    async def run():
        await _fresh(redis_client)
        bucket = TokenBucket(redis_client)
        # 10 per second, capacity 2: spend both tokens, wait for a refill
        assert (await bucket.check("t:refill", limit=10, window_seconds=1, burst=2)).allowed
        assert (await bucket.check("t:refill", limit=10, window_seconds=1, burst=2)).allowed
        assert not (await bucket.check("t:refill", limit=10, window_seconds=1, burst=2)).allowed
        await asyncio.sleep(0.25)
        after = await bucket.check("t:refill", limit=10, window_seconds=1, burst=2)
        await redis_client.aclose()
        return after

    assert asyncio.run(run()).allowed


def test_token_bucket_burst_can_be_bigger_than_rate(redis_client):
    async def run():
        await _fresh(redis_client)
        bucket = TokenBucket(redis_client)
        results = [await bucket.check("t:big", limit=1, window_seconds=3600, burst=4) for _ in range(5)]
        await redis_client.aclose()
        return results

    assert [r.allowed for r in asyncio.run(run())] == [True] * 4 + [False]


def test_token_bucket_is_atomic_under_concurrency(redis_client):
    """50 requests fired at once against a bucket of 10: exactly 10 may pass."""

    async def run():
        await _fresh(redis_client)
        bucket = TokenBucket(redis_client)
        results = await asyncio.gather(*[bucket.check("t:atomic", limit=10, window_seconds=3600) for _ in range(50)])
        await redis_client.aclose()
        return results

    assert sum(r.allowed for r in asyncio.run(run())) == 10


def test_sliding_window_limits_and_recovers(redis_client):
    async def run():
        await _fresh(redis_client)
        window = SlidingWindow(redis_client)
        first = [await window.check("s:a", limit=3, window_seconds=1) for _ in range(5)]
        await asyncio.sleep(1.1)
        later = await window.check("s:a", limit=3, window_seconds=1)
        await redis_client.aclose()
        return first, later

    first, later = asyncio.run(run())
    assert [r.allowed for r in first] == [True] * 3 + [False] * 2
    assert later.allowed  # old requests slid out of the window


def test_sliding_window_is_atomic_under_concurrency(redis_client):
    async def run():
        await _fresh(redis_client)
        window = SlidingWindow(redis_client)
        results = await asyncio.gather(*[window.check("s:atomic", limit=7, window_seconds=60) for _ in range(40)])
        await redis_client.aclose()
        return results

    assert sum(r.allowed for r in asyncio.run(run())) == 7
