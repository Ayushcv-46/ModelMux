"""
Day 50 — End-to-End Lifecycle, Security Hardening & Regression Tests

Covers:
1. Full request lifecycle: auth -> rate limiting -> cache miss/hit -> routing -> retry ->
   fallback -> circuit breaker -> DB logging -> dashboard stats APIs.
2. Regression for Fix #1: upstream/fallback error messages and attempt logs scrub all
   credentials (Bearer, gsk_, AIza, key=, mm_, X-API-Key, X-Admin-Secret).
3. Regression for Fix #2: request-size caps reject oversized messages, too many messages,
   and oversized total payloads with HTTP 422 before hitting providers or rate limiter.
4. Security checks: SHA-256 key hashing (no plaintext in DB), no key_hash in /v1/stats/keys,
   cache isolation across tenants, and no prompt leakage in request logs/APIs.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.auth import create_api_key
from app.cache import ResponseCache
from app.config import AppConfig, ProviderConfig, ReliabilityConfig, RoutingConfig, load_yaml_config
from app.db import ApiKey, Base, RequestLog, get_db, init_db
from app.errors import ProviderError
from app.main import app, get_provider, get_rate_limiter, get_response_cache, get_router
from app.providers.base import BaseProvider
from app.providers.mock import MockProvider
from app.ratelimit import RateLimiter
from app.reliability.circuit_breaker import CircuitState, get_circuit_breaker
from app.reliability.fallback import execute_fallback_chain
from app.reliability.sanitizer import sanitize_error_message
from app.routing.router import Router
from app.routing.strategy import PriorityStrategy
from app.schemas import ChatRequest, ChatResponse, MAX_MESSAGES, MAX_MESSAGE_CHARS, MAX_TOTAL_CONTENT_CHARS, Message
from tests.test_cache_read_write import FakeAsyncCacheRedis
from tests.test_redis_limiter import FakeAsyncRedis

ADMIN_HEADERS = {"X-Admin-Secret": "modelmux-admin-secret-dev"}


class CountingFailingProvider(BaseProvider):
    """Deterministic provider that always fails with a caller-supplied error message."""

    def __init__(self, name: str, message: str = "upstream failure") -> None:
        self.name = name
        self.message = message
        self.call_count = 0

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.call_count += 1
        raise ProviderError(self.message, provider=self.name, status_code=502)


class CountingHealthyProvider(MockProvider):
    """Deterministic zero-delay MockProvider that tracks invocation count."""

    def __init__(self, name: str = "mock_backup", reply: str = "fallback ok") -> None:
        super().__init__(min_delay=0.0, max_delay=0.0, reply=reply)
        self.name = name
        self.call_count = 0

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.call_count += 1
        return await super().complete(request)


@pytest.fixture
def day50_env(monkeypatch):
    """Isolated SQLite DB, fake Redis limiter, fake Redis cache, and clean config."""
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

    base_cfg = load_yaml_config("config.yaml")
    test_cfg = AppConfig(
        routing=RoutingConfig(strategy="priority", priority=["mock_primary", "mock_backup"]),
        reliability=ReliabilityConfig(
            total_timeout_seconds=5.0,
            max_attempts=2,
            base_delay=0.0,
            max_delay=0.0,
            circuit_breaker_failure_threshold=1,
            circuit_breaker_recovery_timeout=60.0,
        ),
        prices=base_cfg.prices,
        providers={
            "mock_primary": ProviderConfig(timeout_seconds=2.0, models=["mock-1"]),
            "mock_backup": ProviderConfig(timeout_seconds=2.0, models=["mock-1"]),
        },
    )
    monkeypatch.setattr(main_module, "load_yaml_config", lambda *a, **kw: test_cfg)

    fake_rl_redis = FakeAsyncRedis()
    fake_cache_redis = FakeAsyncCacheRedis()
    limiter = RateLimiter(fake_rl_redis)
    response_cache = ResponseCache(redis_client=fake_cache_redis, ttl_seconds=300, enabled=True)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_rate_limiter] = lambda: limiter
    app.dependency_overrides[get_response_cache] = lambda: response_cache

    yield session, fake_cache_redis, test_cfg

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_full_request_lifecycle_end_to_end(day50_env):
    """
    Verify complete lifecycle:
    1. Missing auth -> 401.
    2. Cache miss -> primary fails (retries) -> breaker opens -> fallback succeeds -> DB logs attempts & cost.
    3. Repeat deterministic call -> cache hit (0 cost, provider skipped).
    4. Second unique call -> primary skipped immediately by OPEN circuit breaker -> backup answers directly.
    5. Fourth call exceeds rate_limit=3 -> 429 + Retry-After + throttled_count=1.
    6. Dashboard stats APIs (/summary, /providers, /keys, /timeseries, /requests) match DB state.
    """
    session, _, _ = day50_env
    key_rec, api_key = create_api_key(session, name="e2e-key", rate_limit=3, tenant_id="tenant-e2e")
    _, other_key = create_api_key(session, name="other-key", rate_limit=10, tenant_id="tenant-other")

    primary = CountingFailingProvider("mock_primary", message="mock_primary down")
    backup = CountingHealthyProvider("mock_backup", reply="backup answer")
    router = Router(
        providers={"mock_primary": primary, "mock_backup": backup},
        strategy=PriorityStrategy(priority=["mock_primary", "mock_backup"]),
    )
    app.dependency_overrides[get_router] = lambda: router

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}
    payload_1 = {"messages": [{"role": "user", "content": "Secret e2e prompt"}], "temperature": 0.0}

    # 1. Missing auth rejected with 401
    assert client.post("/v1/chat", json=payload_1).status_code == 401

    # 2. First valid call: primary retries twice then trips breaker -> backup succeeds
    r1 = client.post("/v1/chat", headers={**headers, "X-Request-Id": "req_e2e_1"}, json=payload_1)
    assert r1.status_code == 200
    assert r1.json()["provider"] == "mock_backup"
    assert r1.json()["cache_hit"] is False
    assert r1.headers["X-RateLimit-Remaining"] == "2"
    assert primary.call_count == 2
    assert backup.call_count == 1
    assert get_circuit_breaker("mock_primary").state == CircuitState.OPEN

    # 3. Repeat identical call: cache hit skips routing and providers
    r2 = client.post("/v1/chat", headers={**headers, "X-Request-Id": "req_e2e_2"}, json=payload_1)
    assert r2.status_code == 200
    assert r2.json()["cache_hit"] is True
    assert r2.headers["X-RateLimit-Remaining"] == "1"
    assert primary.call_count == 2
    assert backup.call_count == 1

    # 4. Different prompt: OPEN circuit breaker fast-fails primary (call_count stays 2)
    payload_2 = {"messages": [{"role": "user", "content": "Second prompt"}], "temperature": 0.5}
    r3 = client.post("/v1/chat", headers={**headers, "X-Request-Id": "req_e2e_3"}, json=payload_2)
    assert r3.status_code == 200
    assert r3.json()["provider"] == "mock_backup"
    assert r3.headers["X-RateLimit-Remaining"] == "0"
    assert primary.call_count == 2
    assert backup.call_count == 2

    # 5. Fourth call exceeds rate_limit=3 -> HTTP 429 with Retry-After, provider untouched
    r4 = client.post("/v1/chat", headers=headers, json=payload_2)
    assert r4.status_code == 429
    assert int(r4.headers["Retry-After"]) >= 1
    assert r4.headers["X-RateLimit-Remaining"] == "0"
    assert backup.call_count == 2

    # 6. Cache isolation: other tenant with identical payload_1 must miss cache
    other_res = client.post(
        "/v1/chat",
        headers={"Authorization": f"Bearer {other_key}"},
        json=payload_1,
    )
    assert other_res.status_code == 200
    assert other_res.json()["cache_hit"] is False
    assert backup.call_count == 3

    # Verify DB & dashboard backing APIs match for tenant-e2e
    session.expire_all()
    log1 = session.query(RequestLog).filter(RequestLog.request_id == "req_e2e_1").one()
    assert len(log1.attempts) == 3  # 2 failed primary attempts + 1 backup success
    assert "Secret e2e prompt" not in str(log1.attempts)

    summary = client.get("/v1/stats/summary", headers=headers).json()
    assert summary["total_requests"] == 3
    assert summary["cache_hits"] == 1
    assert summary["cache_hit_rate"] == pytest.approx(1 / 3)
    assert summary["error_count"] == 0
    assert summary["total_cost_usd"] > 0

    providers = client.get("/v1/stats/providers", headers=headers).json()
    assert len(providers) == 1
    assert providers[0]["provider"] == "mock_backup"
    assert providers[0]["requests"] == 3

    keys = client.get("/v1/stats/keys", headers=headers).json()
    assert len(keys) == 1
    assert keys[0]["key_id"] == key_rec.id
    assert keys[0]["requests"] == 3
    assert keys[0]["throttled_count"] == 1
    assert "key_hash" not in keys[0]

    ts = client.get("/v1/stats/timeseries", headers=headers, params={"bucket": "hour"}).json()
    assert sum(p["requests"] for p in ts) == 3

    # Plaintext key is never stored in database
    db_key = session.query(ApiKey).filter(ApiKey.id == key_rec.id).one()
    assert db_key.key_hash != api_key
    assert len(db_key.key_hash) == 64

    # Sensitive prompt is never returned in /v1/requests
    req_rows = client.get("/v1/requests", headers=headers, params={"request_id": "req_e2e_1"}).json()
    assert len(req_rows) == 1
    assert "Secret e2e prompt" not in str(req_rows[0])
    assert api_key not in str(req_rows[0])


def test_error_responses_and_fallback_messages_sanitize_secrets(day50_env):
    """
    Regression test for Fix #1:
    Secrets in ProviderError messages (single-provider and AllProvidersFailed) must be
    scrubbed before leaving the gateway or being persisted in attempts JSON.
    """
    session, _, _ = day50_env
    _, api_key = create_api_key(session, name="sec-key", rate_limit=20, tenant_id="tenant-sec")

    leaked_msg = (
        "Failed calling https://api.example.com?key=AIzaSyDummySecretKey1234567890 "
        "with Bearer gsk_supersecret123456789 and mm_abcdef123456789012345678 "
        "X-Admin-Secret: prod-secret-value\nX-API-Key: raw-key-value"
    )
    failing_single = CountingFailingProvider("mock", message=leaked_msg)
    app.dependency_overrides[get_provider] = lambda: failing_single

    client = TestClient(app)
    resp = client.post(
        "/v1/chat",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"messages": [{"role": "user", "content": "trigger error"}], "temperature": 0.5},
    )
    assert resp.status_code == 502
    body_text = resp.text
    for secret in (
        "AIzaSyDummySecretKey1234567890",
        "gsk_supersecret123456789",
        "mm_abcdef123456789012345678",
        "prod-secret-value",
        "raw-key-value",
    ):
        assert secret not in body_text

    # Verify fallback AllProvidersFailed also sanitizes details/message
    p1 = CountingFailingProvider("p1", message=leaked_msg)
    p2 = CountingFailingProvider("p2", message=leaked_msg)
    cfg = AppConfig(
        reliability=ReliabilityConfig(max_attempts=1, base_delay=0.0, total_timeout_seconds=5.0),
    )
    attempts: list[dict] = []

    import asyncio

    with pytest.raises(ProviderError) as exc_info:
        asyncio.run(
            execute_fallback_chain(
                providers=[p1, p2],
                request=ChatRequest(messages=[Message(role="user", content="hi")]),
                cfg=cfg,
                attempts_log=attempts,
            )
        )
    combined = f"{exc_info.value.message} {attempts}"
    for secret in (
        "AIzaSyDummySecretKey1234567890",
        "gsk_supersecret123456789",
        "mm_abcdef123456789012345678",
        "prod-secret-value",
        "raw-key-value",
    ):
        assert secret not in combined

    assert "[REDACTED" in sanitize_error_message(leaked_msg)


def test_request_size_caps_reject_oversized_payloads(day50_env):
    """
    Regression test for Fix #2:
    Messages exceeding MAX_MESSAGE_CHARS, MAX_MESSAGES, or MAX_TOTAL_CONTENT_CHARS
    are rejected with HTTP 422 before hitting providers or consuming rate-limit tokens.
    """
    session, _, _ = day50_env
    _, api_key = create_api_key(session, name="cap-key", rate_limit=5, tenant_id="tenant-cap")
    spy = CountingHealthyProvider("mock")
    app.dependency_overrides[get_provider] = lambda: spy

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}

    # 1. Single message exceeding MAX_MESSAGE_CHARS
    r1 = client.post(
        "/v1/chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "a" * (MAX_MESSAGE_CHARS + 1)}]},
    )
    assert r1.status_code == 422

    # 2. Too many messages exceeding MAX_MESSAGES
    r2 = client.post(
        "/v1/chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "x"} for _ in range(MAX_MESSAGES + 1)]},
    )
    assert r2.status_code == 422

    # 3. Total content length exceeding MAX_TOTAL_CONTENT_CHARS (4 messages * 26,000 = 104,000)
    assert 26_000 <= MAX_MESSAGE_CHARS
    assert 4 * 26_000 > MAX_TOTAL_CONTENT_CHARS
    r3 = client.post(
        "/v1/chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "b" * 26_000} for _ in range(4)]},
    )
    assert r3.status_code == 422

    # Provider was never invoked
    assert spy.call_count == 0
