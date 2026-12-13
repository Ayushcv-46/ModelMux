"""
Day 42 — Store Cost & Database Migration Tests

Verifies:
1. init_db() safely migrates a pre-Day-42 `requests` table to add `cost_usd` and `usage_source`.
2. Cache miss stores hand-verified `cost_usd` and `usage_source='estimated'` for MockProvider.
3. Cache hit stores `cost_usd == 0.0` and `usage_source='cache'`.
4. Provider failures store `cost_usd == 0.0` and `usage_source='estimated'`.
5. Hosted provider responses with actual usage metadata store `usage_source='measured'` and exact cost.
6. GET /v1/requests returns `cost_usd` and `usage_source` per request.
"""

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_api_key
from app.cache import ResponseCache
from app.config import load_yaml_config
from app.db import Base, RequestLog, get_db, init_db
from app.main import app, get_provider, get_rate_limiter, get_response_cache
from app.providers.groq import GroqProvider
from app.providers.mock import MockProvider
from app.ratelimit import InMemoryRateLimiter
from app.stats import estimate_cost
from tests.test_cache_read_write import FakeAsyncCacheRedis


@pytest.fixture
def cost_env():
    """Isolated SQLite DB + FakeAsyncCacheRedis + InMemoryRateLimiter."""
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
    cfg = load_yaml_config("config.yaml")
    response_cache = ResponseCache(
        redis_client=fake_redis,
        ttl_seconds=cfg.cache.ttl_seconds,
        enabled=True,
    )
    limiter = InMemoryRateLimiter()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_response_cache] = lambda: response_cache
    app.dependency_overrides[get_rate_limiter] = lambda: limiter

    yield session, cfg

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_init_db_migrates_legacy_requests_table():
    """Pre-existing `requests` table without cost_usd/usage_source migrates cleanly with defaults."""
    legacy_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    with legacy_engine.connect() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at DATETIME NOT NULL,
                    provider VARCHAR(50) NOT NULL,
                    model VARCHAR(100) NOT NULL,
                    status VARCHAR(30) NOT NULL,
                    latency_ms INTEGER NOT NULL,
                    tokens_in INTEGER NOT NULL,
                    tokens_out INTEGER NOT NULL
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO requests (created_at, provider, model, status, latency_ms, tokens_in, tokens_out)
                VALUES ('2026-01-01 00:00:00', 'mock', 'mock-1', 'success', 10, 5, 5)
                """
            )
        )
        conn.commit()

    # Run Day 42 migration
    init_db(target_engine=legacy_engine)

    columns = {c["name"] for c in inspect(legacy_engine).get_columns("requests")}
    assert "cost_usd" in columns
    assert "usage_source" in columns

    with legacy_engine.connect() as conn:
        row = conn.execute(text("SELECT cost_usd, usage_source FROM requests WHERE id = 1")).fetchone()
        assert row is not None
        assert row[0] == 0.0
        assert row[1] == "estimated"


def test_store_cost_miss_cache_hit_and_failure_in_requests_api(cost_env):
    """
    Verify 3 logged rows:
    1. Cache miss (MockProvider): non-zero cost_usd matching estimate_cost(), usage_source='estimated'.
    2. Cache hit (repeat call): cost_usd == 0.0, cache_hit=True, usage_source='cache'.
    3. Failure (ProviderError): cost_usd == 0.0, usage_source='estimated'.
    """
    session, cfg = cost_env
    _, api_key = create_api_key(session, name="cost-user", rate_limit=100, tenant_id="tenant-cost")

    # 1. MockProvider miss (3 words in, 4 words out -> mock-1: $0.50/1M in, $1.50/1M out)
    app.dependency_overrides[get_provider] = lambda: MockProvider(
        min_delay=0.0,
        max_delay=0.0,
        reply="one two three four",
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}
    miss_payload = {"messages": [{"role": "user", "content": "hi there friend"}], "temperature": 0.0}

    r1 = client.post("/v1/chat", headers=headers, json=miss_payload)
    assert r1.status_code == 200
    assert r1.json()["cache_hit"] is False

    # 2. Identical call -> cache hit -> cost_usd must be 0.0
    r2 = client.post("/v1/chat", headers=headers, json=miss_payload)
    assert r2.status_code == 200
    assert r2.json()["cache_hit"] is True

    # 3. Failing call -> cost_usd must be 0.0
    app.dependency_overrides[get_provider] = lambda: MockProvider(
        min_delay=0.0,
        max_delay=0.0,
        failure_rate=1.0,
        error_kind="500",
    )
    r3 = client.post(
        "/v1/chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "fail this call"}], "temperature": 0.0},
    )
    assert r3.status_code == 502

    # Inspect GET /v1/requests output (newest first: [failure, cache_hit, miss])
    history_resp = client.get("/v1/requests", headers=headers)
    assert history_resp.status_code == 200
    rows = history_resp.json()
    assert len(rows) == 3

    expected_miss_cost = estimate_cost("mock-1", 3, 4, prices=cfg.prices)
    assert expected_miss_cost == pytest.approx(0.0000075)

    # Row 0 (newest): failure
    assert rows[0]["status"] == "ProviderError"
    assert rows[0]["cost_usd"] == 0.0
    assert rows[0]["usage_source"] == "estimated"
    assert rows[0]["cache_hit"] is False

    # Row 1: cache hit
    assert rows[1]["status"] == "success"
    assert rows[1]["cache_hit"] is True
    assert rows[1]["cost_usd"] == 0.0
    assert rows[1]["usage_source"] == "cache"

    # Row 2 (oldest): miss
    assert rows[2]["status"] == "success"
    assert rows[2]["cache_hit"] is False
    assert rows[2]["cost_usd"] == pytest.approx(expected_miss_cost)
    assert rows[2]["usage_source"] == "estimated"


def test_measured_usage_source_and_cost_for_hosted_provider(cost_env):
    """Hosted provider usage metadata is stored with usage_source='measured' and exact cost."""
    session, _ = cost_env
    _, api_key = create_api_key(session, name="groq-user", rate_limit=100, tenant_id="tenant-groq")

    def fake_groq_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Actual provider reply"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 2000},
            },
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(fake_groq_handler))
    groq = GroqProvider(
        api_key="test-key",
        default_model="openai/gpt-oss-120b",
        client=mock_client,
    )
    app.dependency_overrides[get_provider] = lambda: groq

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}
    res = client.post(
        "/v1/chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "Hello"}], "model": "openai/gpt-oss-120b", "temperature": 0.5},
    )
    assert res.status_code == 200

    # openai/gpt-oss-120b: $0.15/1M in, $0.60/1M out -> (1000/1e6)*0.15 + (2000/1e6)*0.60 = 0.00135
    history = client.get("/v1/requests", headers=headers).json()
    assert len(history) == 1
    assert history[0]["tokens_in"] == 1000
    assert history[0]["tokens_out"] == 2000
    assert history[0]["cost_usd"] == pytest.approx(0.00135)
    assert history[0]["usage_source"] == "measured"
