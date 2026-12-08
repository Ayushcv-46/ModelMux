"""
Day 40 — Redis Failure Policy Tests (fail_open vs fail_closed)

Verifies:
1. Independent config switches for `rate_limit.failure_policy` and `cache.failure_policy`.
2. Behavior when Redis is stopped at startup (`app.state.redis = None`).
3. Behavior when Redis crashes mid-request during an active request (during limiter check,
   cache read, or cache write after provider completion).
4. `fail_closed` returns HTTP 503 without calling LLM providers.
5. `fail_open` degrades gracefully and serves traffic via provider routing.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.auth import create_api_key
from app.config import AppConfig, CacheConfig, RateLimitConfig, load_yaml_config
from app.db import Base, get_db, init_db
from app.main import app, get_provider
from app.providers.mock import MockProvider


class SpyMockProvider(MockProvider):
    def __init__(self) -> None:
        super().__init__(min_delay=0.0, max_delay=0.0)
        self.call_count = 0

    async def complete(self, request):
        self.call_count += 1
        return await super().complete(request)


class OutageRedis:
    """Simulates a Redis client that works or fails on demand mid-request."""

    def __init__(
        self,
        fail_script: bool = False,
        fail_get: bool = False,
        fail_set: bool = False,
    ) -> None:
        self.fail_script = fail_script
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.store: dict[str, str] = {}

    def register_script(self, script_text: str):
        parent = self

        async def _run(keys, args):
            if parent.fail_script:
                raise ConnectionError("Redis connection lost during rate-limit check")
            return [1, "0", "9"]

        return _run

    async def get(self, key: str) -> str | None:
        if self.fail_get:
            raise ConnectionError("Redis connection lost during cache read")
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        if self.fail_set:
            raise ConnectionError("Redis connection lost during cache write")
        self.store[key] = value
        return True


@pytest.fixture
def outage_env(monkeypatch):
    """Isolated SQLite DB + SpyMockProvider + saved app.state.redis."""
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

    spy = SpyMockProvider()
    orig_redis = getattr(app.state, "redis", None)
    orig_redis_limiter = getattr(app.state, "redis_rate_limiter", None)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_provider] = lambda: spy

    def set_policies(rate_policy: str = "fail_open", cache_policy: str = "fail_open") -> None:
        cfg = AppConfig(
            rate_limit=RateLimitConfig(failure_policy=rate_policy),  # type: ignore[arg-type]
            cache=CacheConfig(enabled=True, ttl_seconds=300, failure_policy=cache_policy),  # type: ignore[arg-type]
        )
        monkeypatch.setattr(main_module, "load_yaml_config", lambda *a, **kw: cfg)

    yield session, spy, set_policies

    app.state.redis = orig_redis
    app.state.redis_rate_limiter = orig_redis_limiter
    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_config_loads_default_and_custom_failure_policies():
    """config.yaml exposes independent rate_limit and cache failure policies."""
    cfg = load_yaml_config("config.yaml")
    assert cfg.cache.failure_policy == "fail_open"
    assert cfg.rate_limit.failure_policy in ("fail_open", "fail_closed")
    assert Path("docs/decisions.md").is_file()


def test_redis_stopped_with_both_fail_open_succeeds(outage_env):
    """With Redis stopped (app.state.redis=None) and both fail_open, requests succeed."""
    session, spy, set_policies = outage_env
    _, key = create_api_key(session, name="open-key", rate_limit=10, tenant_id="t-open")
    set_policies(rate_policy="fail_open", cache_policy="fail_open")
    app.state.redis = None

    client = TestClient(app)
    res = client.post(
        "/v1/chat",
        headers={"Authorization": f"Bearer {key}"},
        json={"messages": [{"role": "user", "content": "Hello"}], "temperature": 0.0},
    )
    assert res.status_code == 200
    assert res.json()["cache_hit"] is False
    assert spy.call_count == 1


def test_rate_limiter_fail_closed_when_redis_stopped_returns_503(outage_env):
    """When Redis is stopped and rate_limit=fail_closed, return 503 without calling provider."""
    session, spy, set_policies = outage_env
    _, key = create_api_key(session, name="closed-rl", rate_limit=10, tenant_id="t-closed-rl")
    set_policies(rate_policy="fail_closed", cache_policy="fail_open")
    app.state.redis = None

    client = TestClient(app)
    res = client.post(
        "/v1/chat",
        headers={"Authorization": f"Bearer {key}"},
        json={"messages": [{"role": "user", "content": "Hello"}], "temperature": 0.0},
    )
    assert res.status_code == 503
    assert spy.call_count == 0


def test_cache_fail_closed_when_redis_stopped_returns_503(outage_env):
    """When Redis is stopped and cache=fail_closed, cacheable requests return 503 without calling provider."""
    session, spy, set_policies = outage_env
    _, key = create_api_key(session, name="closed-cache", rate_limit=10, tenant_id="t-closed-cache")
    set_policies(rate_policy="fail_open", cache_policy="fail_closed")
    app.state.redis = None

    client = TestClient(app)
    res = client.post(
        "/v1/chat",
        headers={"Authorization": f"Bearer {key}"},
        json={"messages": [{"role": "user", "content": "Hello"}], "temperature": 0.0},
    )
    assert res.status_code == 503
    assert spy.call_count == 0


def test_redis_outage_during_active_request_fail_open(outage_env):
    """
    Simulate Redis dropping mid-request during an active call (first healthy, then Redis
    errors on rate-limit check, cache read, and cache write):
    Under fail_open for both, requests still succeed cleanly via the provider.
    """
    session, spy, set_policies = outage_env
    _, key = create_api_key(session, name="active-open", rate_limit=10, tenant_id="t-active-open")
    set_policies(rate_policy="fail_open", cache_policy="fail_open")

    redis_fake = OutageRedis()
    app.state.redis = redis_fake

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {key}"}
    payload = {"messages": [{"role": "user", "content": "Outage mid-request"}], "temperature": 0.0}

    # 1. Healthy request populates cache
    r1 = client.post("/v1/chat", headers=headers, json=payload)
    assert r1.status_code == 200
    assert r1.json()["cache_hit"] is False
    assert spy.call_count == 1

    # 2. Redis crashes during active request (limiter + cache read + cache write all fail)
    redis_fake.fail_script = True
    redis_fake.fail_get = True
    redis_fake.fail_set = True

    r2 = client.post("/v1/chat", headers=headers, json=payload)
    assert r2.status_code == 200
    assert r2.json()["cache_hit"] is False
    assert spy.call_count == 2


def test_redis_outage_during_active_request_limiter_fail_closed(outage_env):
    """
    Simulate Redis dropping mid-request after an initial healthy call:
    With rate_limit=fail_closed and cache=fail_open, the active request fails closed with 503
    and never invokes the provider.
    """
    session, spy, set_policies = outage_env
    _, key = create_api_key(session, name="active-closed", rate_limit=10, tenant_id="t-active-closed")
    set_policies(rate_policy="fail_closed", cache_policy="fail_open")

    redis_fake = OutageRedis()
    app.state.redis = redis_fake

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {key}"}
    payload = {"messages": [{"role": "user", "content": "Active outage"}], "temperature": 0.0}

    # 1. Healthy request succeeds
    assert client.post("/v1/chat", headers=headers, json=payload).status_code == 200
    assert spy.call_count == 1

    # 2. Redis fails mid-request on limiter check -> 503, provider NOT called
    redis_fake.fail_script = True
    r2 = client.post("/v1/chat", headers=headers, json=payload)
    assert r2.status_code == 503
    assert spy.call_count == 1


def test_redis_outage_during_cache_write_after_provider_call(outage_env):
    """
    Simulate Redis dropping right between cache read (miss) and cache write (after provider answers):
    - Under cache=fail_open: provider response is still returned (200 OK).
    - Under cache=fail_closed: returns 503.
    """
    session, spy, set_policies = outage_env
    _, key = create_api_key(session, name="write-outage", rate_limit=10, tenant_id="t-write")

    redis_fake = OutageRedis(fail_set=True)
    app.state.redis = redis_fake
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {key}"}
    payload = {"messages": [{"role": "user", "content": "Write outage"}], "temperature": 0.0}

    set_policies(rate_policy="fail_open", cache_policy="fail_open")
    r_open = client.post("/v1/chat", headers=headers, json=payload)
    assert r_open.status_code == 200
    assert r_open.json()["cache_hit"] is False
    assert spy.call_count == 1

    set_policies(rate_policy="fail_open", cache_policy="fail_closed")
    r_closed = client.post("/v1/chat", headers=headers, json=payload)
    assert r_closed.status_code == 503
    assert spy.call_count == 2
