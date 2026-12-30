"""
Day 58 — Live Redis Integration Tests.

Verifies real Redis connectivity, atomic Lua token-bucket rate limiting
(`bucket.lua` via EVALSHA), and exact-match response caching with TTL when
TEST_REDIS_URL is configured. Uses UUID-prefixed keys and deletes them in
cleanup so existing Redis data is never modified.
Skipped automatically when TEST_REDIS_URL is not set.
"""

import os
import uuid

import pytest
import redis.asyncio as aioredis

from app.cache import ResponseCache
from app.ratelimit import RateLimiter
from app.schemas import ChatResponse


@pytest.mark.skipif(
    not os.getenv("TEST_REDIS_URL"),
    reason="Set TEST_REDIS_URL to run live Redis integration tests.",
)
@pytest.mark.asyncio
async def test_live_redis_limiter_and_response_cache():
    """Verify PING, atomic Lua rate limiting, key isolation, and cached round-trip on live Redis."""
    redis_url = os.environ["TEST_REDIS_URL"]
    client = aioredis.from_url(redis_url, decode_responses=True, socket_connect_timeout=3.0)

    prefix = f"ci:{uuid.uuid4().hex[:10]}:"
    key_a = f"{prefix}a"
    key_b = f"{prefix}b"
    cache_key = f"{prefix}cache:chat"
    limiter = RateLimiter(redis_client=client, key_prefix=f"{prefix}rl:")

    try:
        assert await client.ping() is True

        # Atomic Lua token bucket: capacity=2, very low refill so no refill during test
        allowed1, _ = await limiter.check(key_id=key_a, capacity=2.0, refill_rate=0.01)
        remaining1 = limiter.last_remaining
        allowed2, _ = await limiter.check(key_id=key_a, capacity=2.0, refill_rate=0.01)
        remaining2 = limiter.last_remaining
        allowed3, retry_after = await limiter.check(key_id=key_a, capacity=2.0, refill_rate=0.01)

        assert (allowed1, remaining1) == (True, 1)
        assert (allowed2, remaining2) == (True, 0)
        assert allowed3 is False
        assert retry_after > 0.0

        # Independent bucket for a second key must still be allowed
        allowed_b, _ = await limiter.check(key_id=key_b, capacity=2.0, refill_rate=0.01)
        assert allowed_b is True

        # Real Redis response cache set/get + TTL + cache_hit flag
        cache = ResponseCache(redis_client=client, ttl_seconds=60, enabled=True)
        resp = ChatResponse(
            text="Cached mock reply",
            provider="mock",
            model="mock-1",
            tokens_in=3,
            tokens_out=3,
            latency_ms=25.0,
        )
        assert await cache.set(cache_key, resp) is True
        ttl = await client.ttl(cache_key)
        assert 0 < ttl <= 60

        cached = await cache.get(cache_key)
        assert cached is not None
        assert cached.cache_hit is True
        assert cached.text == "Cached mock reply"
        assert cached.provider == "mock"
    finally:
        keys = await client.keys(f"{prefix}*")
        if keys:
            await client.delete(*keys)
        await client.aclose()
