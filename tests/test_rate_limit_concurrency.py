"""
Day 37 — Rate Limiter Concurrency & Isolation Tests

Verifies:
1. Firing 200 parallel requests at a rate limit of 50 allows exactly 50 and rejects 150 with HTTP 429.
2. Zero off-by-one errors under concurrent `asyncio.gather` execution within the refill window.
3. Two separate API keys run concurrently in the same `asyncio.gather` batch remain strictly isolated
   and each receives its exact per-key allowance.
4. `InMemoryRateLimiter` also enforces exact limits and isolation under 200 concurrent calls.
"""

import asyncio

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_api_key
from app.db import Base, RequestLog, get_db, init_db
from app.main import app, get_provider, get_rate_limiter
from app.providers.mock import MockProvider
from app.ratelimit import InMemoryRateLimiter, RateLimiter
from tests.test_redis_limiter import FakeAsyncRedis


@pytest.fixture
def concurrency_db():
    """Isolated in-memory SQLite DB + MockProvider for Day 37 concurrency tests."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(target_engine=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_provider] = lambda: MockProvider(min_delay=0.0, max_delay=0.0)

    yield session

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_provider, None)
    app.dependency_overrides.pop(get_rate_limiter, None)


@pytest.mark.asyncio
async def test_200_parallel_requests_at_limit_50_allows_exactly_50(concurrency_db):
    """
    Day 37 Core Goal:
    Fire 200 parallel requests at rate_limit=50 using asyncio.gather.
    Verify exactly 50 succeed (200 OK) and 150 are rejected (429 Too Many Requests)
    within the refill window, with no off-by-one over-allowance.
    """
    _, api_key = create_api_key(
        concurrency_db,
        name="burst-50-key",
        rate_limit=50,
        tenant_id="tenant-burst-50",
    )

    fake_redis = FakeAsyncRedis()
    limiter = RateLimiter(fake_redis)

    # Pin clock within the refill window so slow CI/Windows runners don't refill a 51st token mid-burst
    orig_check = limiter.check

    async def fixed_window_check(key_id, capacity=None, refill_rate=None, cost=1.0, now=None):
        return await orig_check(
            key_id=key_id,
            capacity=capacity,
            refill_rate=refill_rate,
            cost=cost,
            now=1000.0,
        )

    limiter.check = fixed_window_check  # type: ignore[method-assign]
    app.dependency_overrides[get_rate_limiter] = lambda: limiter

    payload = {"messages": [{"role": "user", "content": "Concurrency check"}]}
    headers = {"Authorization": f"Bearer {api_key}"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(
            *(client.post("/v1/chat", headers=headers, json=payload) for _ in range(200))
        )

    ok_responses = [r for r in responses if r.status_code == 200]
    throttled_responses = [r for r in responses if r.status_code == 429]

    assert len(ok_responses) == 50
    assert len(throttled_responses) == 150

    for r in throttled_responses:
        assert int(r.headers["Retry-After"]) >= 1
        assert r.headers["X-RateLimit-Remaining"] == "0"

    concurrency_db.expire_all()
    assert concurrency_db.query(RequestLog).filter(RequestLog.tenant_id == "tenant-burst-50").count() == 50


@pytest.mark.asyncio
async def test_concurrent_two_keys_isolation_and_exact_limits(concurrency_db):
    """
    Day 37 Engineering Refinement:
    Fire concurrent requests for two separate API keys in the same asyncio.gather batch:
    - Key A (rate_limit=50): 120 parallel requests -> exactly 50 succeed, 70 throttled.
    - Key B (rate_limit=20): 60 parallel requests -> exactly 20 succeed, 40 throttled.
    Prove per-key isolation and exact limits under contention.
    """
    _, key_a = create_api_key(concurrency_db, name="concurrent-a", rate_limit=50, tenant_id="tenant-a")
    _, key_b = create_api_key(concurrency_db, name="concurrent-b", rate_limit=20, tenant_id="tenant-b")

    fake_redis = FakeAsyncRedis()
    limiter = RateLimiter(fake_redis)

    # Pin clock within the refill window so slow CI/Windows runners don't refill a 51st token mid-burst
    orig_check = limiter.check

    async def fixed_window_check(key_id, capacity=None, refill_rate=None, cost=1.0, now=None):
        return await orig_check(
            key_id=key_id,
            capacity=capacity,
            refill_rate=refill_rate,
            cost=cost,
            now=1000.0,
        )

    limiter.check = fixed_window_check  # type: ignore[method-assign]
    app.dependency_overrides[get_rate_limiter] = lambda: limiter

    payload = {"messages": [{"role": "user", "content": "Isolation check"}]}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        tasks_a = [
            client.post("/v1/chat", headers={"Authorization": f"Bearer {key_a}"}, json=payload)
            for _ in range(120)
        ]
        tasks_b = [
            client.post("/v1/chat", headers={"Authorization": f"Bearer {key_b}"}, json=payload)
            for _ in range(60)
        ]
        # Interleave tasks so both keys contend concurrently
        interleaved = [t for pair in zip(tasks_a, tasks_b) for t in pair] + tasks_a[len(tasks_b) :]
        all_responses = await asyncio.gather(*interleaved)

    # Split responses back by key using the request Authorization header
    responses_a = [r for r in all_responses if r.request.headers["Authorization"] == f"Bearer {key_a}"]
    responses_b = [r for r in all_responses if r.request.headers["Authorization"] == f"Bearer {key_b}"]

    ok_a = [r for r in responses_a if r.status_code == 200]
    throttled_a = [r for r in responses_a if r.status_code == 429]
    ok_b = [r for r in responses_b if r.status_code == 200]
    throttled_b = [r for r in responses_b if r.status_code == 429]

    assert len(ok_a) == 50
    assert len(throttled_a) == 70
    assert len(ok_b) == 20
    assert len(throttled_b) == 40

    concurrency_db.expire_all()
    assert concurrency_db.query(RequestLog).filter(RequestLog.tenant_id == "tenant-a").count() == 50
    assert concurrency_db.query(RequestLog).filter(RequestLog.tenant_id == "tenant-b").count() == 20


@pytest.mark.asyncio
async def test_in_memory_limiter_200_parallel_and_two_key_isolation():
    """InMemoryRateLimiter also never over-allows across 200 parallel checks and isolates keys."""
    limiter = InMemoryRateLimiter()

    tasks_a = [limiter.check("key_a", capacity=50.0, refill_rate=50.0 / 60.0, now=100.0) for _ in range(200)]
    tasks_b = [limiter.check("key_b", capacity=15.0, refill_rate=15.0 / 60.0, now=100.0) for _ in range(40)]

    results = await asyncio.gather(*(tasks_a + tasks_b))
    results_a = results[:200]
    results_b = results[200:]

    assert sum(1 for allowed, _ in results_a if allowed) == 50
    assert sum(1 for allowed, _ in results_a if not allowed) == 150
    assert sum(1 for allowed, _ in results_b if allowed) == 15
    assert sum(1 for allowed, _ in results_b if not allowed) == 25


@pytest.mark.asyncio
async def test_rate_limiter_200_parallel_real_clock_within_refill_time():
    """
    Fire 200 concurrent RateLimiter.check() calls using the real wall-clock
    (no pinned `now`) at capacity=50, refill_rate=50/60.
    Completes well within the 1.2s refill window and allows exactly 50.
    """
    fake_redis = FakeAsyncRedis()
    limiter = RateLimiter(fake_redis, default_capacity=50.0, default_refill_rate=50.0 / 60.0)

    results = await asyncio.gather(*(limiter.check("real_clock_key") for _ in range(200)))
    allowed_count = sum(1 for allowed, _ in results if allowed)
    rejected_count = sum(1 for allowed, _ in results if not allowed)

    assert allowed_count == 50
    assert rejected_count == 150
