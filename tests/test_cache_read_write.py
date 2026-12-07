"""
Day 39 — Cache Read and Write Integration & Unit Tests

Verifies:
1. Cache check runs before routing; 1st call is cache_hit=False, stores in Redis with config TTL.
2. 2nd identical call skips routing & provider completely, returns cache_hit=True in milliseconds.
3. Both ChatResponse and RequestLog (and GET /v1/requests) record the cache_hit flag.
4. Temperature > 0 skips caching unless force_cache=True.
5. Failures (ProviderError) and empty/unfinished responses are never cached.
6. Tenant/key isolation: Tenant B never receives Tenant A's cached response.
"""

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_api_key
from app.cache import ResponseCache
from app.config import load_yaml_config
from app.db import Base, RequestLog, get_db, init_db
from app.main import app, get_provider, get_rate_limiter, get_response_cache, get_router
from app.providers.mock import MockProvider
from app.ratelimit import InMemoryRateLimiter
from app.schemas import ChatRequest, ChatResponse, Message


class FakeAsyncCacheRedis:
    """Minimal in-memory async Redis fake supporting string get/set with TTL."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[str, float | None]] = {}
        self.set_calls: list[tuple[str, int | None]] = []

    async def get(self, key: str) -> str | None:
        entry = self.store.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self.store.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        expires_at = (time.monotonic() + ex) if ex is not None else None
        self.store[key] = (value, expires_at)
        self.set_calls.append((key, ex))
        return True


class SpyMockProvider(MockProvider):
    """MockProvider that records calls and returns unique replies per invocation."""

    def __init__(self, delay: float = 0.0, failure_rate: float = 0.0, error_kind: str = "500") -> None:
        super().__init__(min_delay=delay, max_delay=delay, failure_rate=failure_rate, error_kind=error_kind)
        self.call_count = 0

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.call_count += 1
        resp = await super().complete(request)
        resp.text = f"reply-{self.call_count}"
        return resp


@pytest.fixture
def cache_env():
    """Isolated SQLite DB, SpyMockProvider, FakeAsyncCacheRedis, and rate limiter."""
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

    fake_redis = FakeAsyncCacheRedis()
    cfg = load_yaml_config()
    response_cache = ResponseCache(
        redis_client=fake_redis,
        ttl_seconds=cfg.cache.ttl_seconds,
        enabled=True,
    )
    limiter = InMemoryRateLimiter()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_response_cache] = lambda: response_cache
    app.dependency_overrides[get_rate_limiter] = lambda: limiter

    yield session, fake_redis, response_cache, cfg

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_second_identical_call_is_cache_hit_and_skips_provider(cache_env):
    """
    1st call (temp=0): misses cache, calls slow provider (~150ms), stores with config TTL, cache_hit=False.
    2nd call (temp=0): hits cache before routing, skips provider, returns same text in ms with cache_hit=True.
    """
    session, fake_redis, _, cfg = cache_env
    _, api_key = create_api_key(session, name="cache-user", rate_limit=100, tenant_id="tenant-cache")

    spy = SpyMockProvider(delay=0.15)
    app.dependency_overrides[get_provider] = lambda: spy

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {
        "messages": [{"role": "user", "content": "What is a token bucket?"}],
        "temperature": 0.0,
    }

    # 1st call -> cache miss
    r1 = client.post("/v1/chat", headers=headers, json=payload)
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["cache_hit"] is False
    assert body1["text"] == "reply-1"
    assert spy.call_count == 1
    assert len(fake_redis.set_calls) == 1
    assert fake_redis.set_calls[0][1] == cfg.cache.ttl_seconds

    # 2nd identical call -> cache hit, provider skipped, returns in milliseconds
    r2 = client.post("/v1/chat", headers=headers, json=payload)
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["cache_hit"] is True
    assert body2["text"] == "reply-1"
    assert body2["latency_ms"] < 50.0
    assert spy.call_count == 1

    # Verify both RequestLog rows and /v1/requests expose cache_hit
    session.expire_all()
    logs = session.query(RequestLog).order_by(RequestLog.id.asc()).all()
    assert len(logs) == 2
    assert logs[0].cache_hit is False
    assert logs[1].cache_hit is True
    assert logs[1].routing_decision == "cache"
    assert logs[1].attempts == []

    hist = client.get("/v1/requests", headers=headers)
    assert hist.status_code == 200
    assert hist.json()[0]["cache_hit"] is True
    assert hist.json()[1]["cache_hit"] is False


def test_cache_check_happens_before_routing(cache_env):
    """On a cache hit, router.get_providers() is never called."""
    session, _, _, _ = cache_env
    _, api_key = create_api_key(session, name="router-skip", rate_limit=100, tenant_id="tenant-rskip")

    class CountingRouter:
        strategy = type("S", (), {"name": "PriorityStrategy"})()

        def __init__(self) -> None:
            self.get_providers_calls = 0
            self.spy = SpyMockProvider(delay=0.0)

        def get_primary_provider(self, request=None):
            return self.spy

        def get_providers(self, request=None):
            self.get_providers_calls += 1
            return [self.spy]

    counting_router = CountingRouter()
    app.dependency_overrides[get_router] = lambda: counting_router

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {"messages": [{"role": "user", "content": "Route skip check"}], "temperature": 0.0}

    assert client.post("/v1/chat", headers=headers, json=payload).json()["cache_hit"] is False
    assert counting_router.get_providers_calls == 1

    assert client.post("/v1/chat", headers=headers, json=payload).json()["cache_hit"] is True
    assert counting_router.get_providers_calls == 1
    assert counting_router.spy.call_count == 1


def test_temperature_above_zero_skips_cache_unless_forced(cache_env):
    """temperature > 0 bypasses cache unless force_cache=True."""
    session, fake_redis, _, _ = cache_env
    _, api_key = create_api_key(session, name="temp-user", rate_limit=100, tenant_id="tenant-temp")

    spy = SpyMockProvider(delay=0.0)
    app.dependency_overrides[get_provider] = lambda: spy

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}

    # Unforced temperature=0.7 -> never cached
    unforced = {"messages": [{"role": "user", "content": "Creative prompt"}], "temperature": 0.7}
    r1 = client.post("/v1/chat", headers=headers, json=unforced)
    r2 = client.post("/v1/chat", headers=headers, json=unforced)
    assert r1.json()["cache_hit"] is False
    assert r2.json()["cache_hit"] is False
    assert r1.json()["text"] == "reply-1"
    assert r2.json()["text"] == "reply-2"
    assert spy.call_count == 2
    assert len(fake_redis.store) == 0

    # Forced temperature=0.7 -> cached on 1st call, hit on 2nd call
    forced = {**unforced, "force_cache": True}
    f1 = client.post("/v1/chat", headers=headers, json=forced)
    f2 = client.post("/v1/chat", headers=headers, json=forced)
    assert f1.json()["cache_hit"] is False
    assert f2.json()["cache_hit"] is True
    assert f1.json()["text"] == "reply-3"
    assert f2.json()["text"] == "reply-3"
    assert spy.call_count == 3


def test_failures_are_never_cached(cache_env):
    """ProviderError failures must not be written to Redis."""
    session, fake_redis, _, _ = cache_env
    _, api_key = create_api_key(session, name="fail-user", rate_limit=100, tenant_id="tenant-fail")

    failing_spy = SpyMockProvider(failure_rate=1.0, error_kind="500")
    app.dependency_overrides[get_provider] = lambda: failing_spy

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {"messages": [{"role": "user", "content": "Fail safely"}], "temperature": 0.0}

    r1 = client.post("/v1/chat", headers=headers, json=payload)
    assert r1.status_code == 502
    assert len(fake_redis.store) == 0

    # Swap to healthy provider -> next call succeeds (was not poisoned by prior failure)
    healthy_spy = SpyMockProvider(failure_rate=0.0)
    app.dependency_overrides[get_provider] = lambda: healthy_spy
    r2 = client.post("/v1/chat", headers=headers, json=payload)
    assert r2.status_code == 200
    assert r2.json()["cache_hit"] is False
    assert healthy_spy.call_count == 1


def test_tenant_cache_isolation(cache_env):
    """Tenant B must never receive Tenant A's cached response for an identical request."""
    session, _, _, _ = cache_env
    _, key_a = create_api_key(session, name="tenant-a-key", rate_limit=100, tenant_id="tenant-a")
    _, key_b = create_api_key(session, name="tenant-b-key", rate_limit=100, tenant_id="tenant-b")

    spy = SpyMockProvider(delay=0.0)
    app.dependency_overrides[get_provider] = lambda: spy

    client = TestClient(app)
    payload = {"messages": [{"role": "user", "content": "Secret tenant prompt"}], "temperature": 0.0}

    ra = client.post("/v1/chat", headers={"Authorization": f"Bearer {key_a}"}, json=payload)
    assert ra.status_code == 200
    assert ra.json()["cache_hit"] is False
    assert ra.json()["text"] == "reply-1"

    # Identical payload from Tenant B -> must MISS cache and hit provider
    rb = client.post("/v1/chat", headers={"Authorization": f"Bearer {key_b}"}, json=payload)
    assert rb.status_code == 200
    assert rb.json()["cache_hit"] is False
    assert rb.json()["text"] == "reply-2"
    assert spy.call_count == 2


@pytest.mark.asyncio
async def test_response_cache_skips_empty_text_and_respects_ttl():
    """ResponseCache refuses empty responses and expires entries after TTL."""
    fake_redis = FakeAsyncCacheRedis()
    cache = ResponseCache(redis_client=fake_redis, ttl_seconds=1, enabled=True)
    req = ChatRequest(messages=[Message(role="user", content="hi")], temperature=0.0)

    empty_resp = ChatResponse(
        text="   ",
        provider="mock",
        model="mock-1",
        tokens_in=1,
        tokens_out=0,
        latency_ms=1.0,
    )
    assert await cache.set("k1", empty_resp) is False
    assert await cache.get("k1") is None

    valid_resp = ChatResponse(
        text="hello",
        provider="mock",
        model="mock-1",
        tokens_in=1,
        tokens_out=1,
        latency_ms=5.0,
    )
    assert await cache.set("k2", valid_resp, ttl_seconds=1) is True
    hit = await cache.get("k2")
    assert hit is not None
    assert hit.cache_hit is True
    assert hit.text == "hello"

    # Simulate TTL expiration
    fake_redis.store["k2"] = (fake_redis.store["k2"][0], time.monotonic() - 0.1)
    assert await cache.get("k2") is None
