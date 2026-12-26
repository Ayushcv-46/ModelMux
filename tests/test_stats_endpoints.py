"""
Day 46 — Provider, API Key, and Timeseries Stats Endpoint Tests

Verifies:
1. GET /v1/stats/providers: requests, error_rate, p50_ms, p95_ms, p99_ms, cost_usd.
2. GET /v1/stats/keys: requests, throttled_count, cost_usd (plus live /v1/chat 429 tracking).
3. GET /v1/stats/timeseries: minute and hour bucketing.
4. Reused Day 45 `from`/`to` Pydantic validation (422 on invalid dates or from > to).
5. Tenant isolation and admin-only global aggregates (401 unauthenticated, 403 cross-tenant/revoked).
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_api_key
from app.db import Base, RequestLog, get_db, init_db
from app.main import app, get_provider, get_rate_limiter
from app.providers.mock import MockProvider
from app.ratelimit import InMemoryRateLimiter

ADMIN_HEADERS = {"X-Admin-Secret": "modelmux-admin-secret-dev"}


@pytest.fixture
def stats_api_db():
    """Isolated SQLite DB seeded with a known multi-tenant dataset for Day 46 tests."""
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

    in_mem_limiter = InMemoryRateLimiter()
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_provider] = lambda: MockProvider(min_delay=0.0, max_delay=0.0)
    app.dependency_overrides[get_rate_limiter] = lambda: in_mem_limiter

    # Create keys across two tenants (tenant-alpha has 2 keys, tenant-beta has 1 key + 1 revoked)
    key_a1_rec, key_a1 = create_api_key(session, name="alpha-primary", rate_limit=60, tenant_id="tenant-alpha")
    key_a2_rec, key_a2 = create_api_key(session, name="alpha-secondary", rate_limit=30, tenant_id="tenant-alpha")
    key_b_rec, key_b = create_api_key(session, name="beta-primary", rate_limit=10, tenant_id="tenant-beta")
    rev_rec, key_revoked = create_api_key(session, name="beta-revoked", rate_limit=10, tenant_id="tenant-beta")
    rev_rec.active = False

    key_a1_rec.throttled_count = 3
    key_a2_rec.throttled_count = 1
    key_b_rec.throttled_count = 5
    session.commit()

    base = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)

    # Known 6-row dataset:
    # - groq (tenant-alpha, key_a1): latencies [10, 20, 30, 40, 50] -> p50=30.0, p95=48.0, p99=49.6
    #   4 rows for key_a1, 1 row for key_a2? Let's make:
    #   - r1..r4: groq, tenant-alpha, key_a1 (10, 20, 30, 40ms; r4 error; costs 0.001, 0.002, 0.003, 0.0)
    #   - r5: groq, tenant-beta, key_b (50ms, success, cost 0.004)
    #   - r6: mock, tenant-alpha, key_a2 (100ms, success, cost 0.005)
    # Timestamps:
    #   r1: 10:00:10
    #   r2: 10:00:45
    #   r3: 10:01:15
    #   r4: 10:01:50
    #   r5: 11:10:05
    #   r6: 11:10:40
    rows = [
        RequestLog(
            request_id="k1",
            tenant_id="tenant-alpha",
            api_key_id=key_a1_rec.id,
            created_at=base + timedelta(seconds=10),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=10,
            cost_usd=0.001,
        ),
        RequestLog(
            request_id="k2",
            tenant_id="tenant-alpha",
            api_key_id=key_a1_rec.id,
            created_at=base + timedelta(seconds=45),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=20,
            cost_usd=0.002,
        ),
        RequestLog(
            request_id="k3",
            tenant_id="tenant-alpha",
            api_key_id=key_a1_rec.id,
            created_at=base + timedelta(minutes=1, seconds=15),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=30,
            cost_usd=0.003,
        ),
        RequestLog(
            request_id="k4",
            tenant_id="tenant-alpha",
            api_key_id=key_a1_rec.id,
            created_at=base + timedelta(minutes=1, seconds=50),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="ProviderTimeout",
            latency_ms=40,
            cost_usd=0.0,
        ),
        RequestLog(
            request_id="k5",
            tenant_id="tenant-beta",
            api_key_id=key_b_rec.id,
            created_at=base + timedelta(hours=1, minutes=10, seconds=5),
            provider="groq",
            model="openai/gpt-oss-120b",
            status="success",
            latency_ms=50,
            cost_usd=0.004,
        ),
        RequestLog(
            request_id="k6",
            tenant_id="tenant-alpha",
            api_key_id=key_a2_rec.id,
            created_at=base + timedelta(hours=1, minutes=10, seconds=40),
            provider="mock",
            model="mock-1",
            status="success",
            latency_ms=100,
            cost_usd=0.005,
        ),
    ]
    session.add_all(rows)
    session.commit()

    yield {
        "session": session,
        "key_a1": key_a1,
        "key_a2": key_a2,
        "key_b": key_b,
        "key_revoked": key_revoked,
        "ids": {
            "a1": key_a1_rec.id,
            "a2": key_a2_rec.id,
            "b": key_b_rec.id,
            "rev": rev_rec.id,
        },
    }

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_stats_endpoints_require_auth_and_reject_revoked_keys(stats_api_db):
    """All three Day 46 endpoints reject missing/invalid creds (401) and revoked keys (403)."""
    client = TestClient(app)
    for path in ("/v1/stats/providers", "/v1/stats/keys", "/v1/stats/timeseries"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer mm_bogus"}).status_code == 401
        assert client.get(path, headers={"X-Admin-Secret": "wrong-secret"}).status_code == 401
        assert client.get(path, headers={"Authorization": f"Bearer {stats_api_db['key_revoked']}"}).status_code == 403


def test_providers_endpoint_admin_global_vs_tenant_scoped(stats_api_db):
    """GET /v1/stats/providers returns accurate global stats for admin and scoped stats for tenants."""
    client = TestClient(app)

    # Admin global view: groq has [10,20,30,40,50] (5 reqs, 1 err, $0.010); mock has [100] (1 req, $0.005)
    admin_resp = client.get("/v1/stats/providers", headers=ADMIN_HEADERS)
    assert admin_resp.status_code == 200
    by_prov = {p["provider"]: p for p in admin_resp.json()}
    assert set(by_prov.keys()) == {"groq", "mock"}

    assert by_prov["groq"]["requests"] == 5
    assert by_prov["groq"]["error_count"] == 1
    assert by_prov["groq"]["error_rate"] == pytest.approx(0.2)
    assert by_prov["groq"]["p50_ms"] == 30.0
    assert by_prov["groq"]["p95_ms"] == 48.0
    assert by_prov["groq"]["p99_ms"] == 49.6
    assert by_prov["groq"]["cost_usd"] == pytest.approx(0.010)

    assert by_prov["mock"]["requests"] == 1
    assert by_prov["mock"]["p50_ms"] == 100.0
    assert by_prov["mock"]["p95_ms"] == 100.0
    assert by_prov["mock"]["cost_usd"] == pytest.approx(0.005)

    # Tenant-beta key sees ONLY groq (1 req at 50ms, $0.004)
    beta_resp = client.get(
        "/v1/stats/providers",
        headers={"Authorization": f"Bearer {stats_api_db['key_b']}"},
    )
    assert beta_resp.status_code == 200
    beta_data = beta_resp.json()
    assert len(beta_data) == 1
    assert beta_data[0]["provider"] == "groq"
    assert beta_data[0]["requests"] == 1
    assert beta_data[0]["p50_ms"] == 50.0
    assert beta_data[0]["cost_usd"] == pytest.approx(0.004)

    # Cross-tenant request rejected with 403
    forbidden = client.get(
        "/v1/stats/providers",
        headers={"Authorization": f"Bearer {stats_api_db['key_b']}"},
        params={"tenant_id": "tenant-alpha"},
    )
    assert forbidden.status_code == 403


def test_keys_endpoint_admin_global_and_owner_scoping(stats_api_db):
    """GET /v1/stats/keys enforces owner scoping and admin-only global view."""
    client = TestClient(app)
    ids = stats_api_db["ids"]

    # Admin sees all 4 keys
    admin_resp = client.get("/v1/stats/keys", headers=ADMIN_HEADERS)
    assert admin_resp.status_code == 200
    by_id = {item["key_id"]: item for item in admin_resp.json()}
    assert set(by_id.keys()) == {ids["a1"], ids["a2"], ids["b"], ids["rev"]}

    assert by_id[ids["a1"]]["requests"] == 4
    assert by_id[ids["a1"]]["throttled_count"] == 3
    assert by_id[ids["a1"]]["cost_usd"] == pytest.approx(0.006)

    assert by_id[ids["a2"]]["requests"] == 1
    assert by_id[ids["a2"]]["throttled_count"] == 1
    assert by_id[ids["a2"]]["cost_usd"] == pytest.approx(0.005)

    assert by_id[ids["b"]]["requests"] == 1
    assert by_id[ids["b"]]["throttled_count"] == 5
    assert by_id[ids["b"]]["cost_usd"] == pytest.approx(0.004)

    # Tenant-alpha owner sees only tenant-alpha keys (a1, a2)
    alpha_resp = client.get(
        "/v1/stats/keys",
        headers={"Authorization": f"Bearer {stats_api_db['key_a1']}"},
    )
    assert alpha_resp.status_code == 200
    alpha_ids = {item["key_id"] for item in alpha_resp.json()}
    assert alpha_ids == {ids["a1"], ids["a2"]}

    # Cross-tenant query is forbidden
    assert (
        client.get(
            "/v1/stats/keys",
            headers={"Authorization": f"Bearer {stats_api_db['key_a1']}"},
            params={"tenant_id": "tenant-beta"},
        ).status_code
        == 403
    )


def test_timeseries_endpoint_minute_and_hour_buckets_and_validation(stats_api_db):
    """GET /v1/stats/timeseries buckets by minute/hour and validates bucket + from/to."""
    client = TestClient(app)

    # Minute buckets (global admin):
    # 10:00 -> 2 reqs ($0.003), 10:01 -> 2 reqs (1 err, $0.003), 11:10 -> 2 reqs ($0.009)
    min_resp = client.get(
        "/v1/stats/timeseries",
        headers=ADMIN_HEADERS,
        params={"bucket": "minute"},
    )
    assert min_resp.status_code == 200
    pts = min_resp.json()
    assert len(pts) == 3

    assert pts[0]["bucket_start"].startswith("2026-12-25T10:00:00")
    assert pts[0]["requests"] == 2
    assert pts[0]["error_count"] == 0
    assert pts[0]["cost_usd"] == pytest.approx(0.003)

    assert pts[1]["bucket_start"].startswith("2026-12-25T10:01:00")
    assert pts[1]["requests"] == 2
    assert pts[1]["error_count"] == 1
    assert pts[1]["cost_usd"] == pytest.approx(0.003)

    assert pts[2]["bucket_start"].startswith("2026-12-25T11:10:00")
    assert pts[2]["requests"] == 2
    assert pts[2]["cost_usd"] == pytest.approx(0.009)

    # Hour buckets with time-range filter [10:00Z, 10:59Z] -> single bucket 10:00 with 4 reqs
    hr_resp = client.get(
        "/v1/stats/timeseries",
        headers=ADMIN_HEADERS,
        params={
            "bucket": "hour",
            "from": "2026-12-25T10:00:00Z",
            "to": "2026-12-25T10:59:59Z",
        },
    )
    assert hr_resp.status_code == 200
    hr_pts = hr_resp.json()
    assert len(hr_pts) == 1
    assert hr_pts[0]["bucket_start"].startswith("2026-12-25T10:00:00")
    assert hr_pts[0]["requests"] == 4
    assert hr_pts[0]["error_count"] == 1
    assert hr_pts[0]["cost_usd"] == pytest.approx(0.006)

    # Validation errors -> 422
    assert (
        client.get("/v1/stats/timeseries", headers=ADMIN_HEADERS, params={"bucket": "week"}).status_code
        == 422
    )
    assert (
        client.get(
            "/v1/stats/timeseries",
            headers=ADMIN_HEADERS,
            params={"from": "2026-12-25T12:00:00Z", "to": "2026-12-25T10:00:00Z"},
        ).status_code
        == 422
    )


def test_timeseries_endpoint_tenant_isolation_and_cross_tenant_rejection(stats_api_db):
    """Non-admin keys only see their own timeseries buckets and get 403 for other tenants."""
    client = TestClient(app)

    # tenant-alpha has 5 requests: 10:00 (2), 10:01 (2, 1 err), 11:10 (1, mock $0.005)
    alpha_resp = client.get(
        "/v1/stats/timeseries",
        headers={"Authorization": f"Bearer {stats_api_db['key_a1']}"},
        params={"bucket": "minute"},
    )
    assert alpha_resp.status_code == 200
    alpha_pts = alpha_resp.json()
    assert sum(p["requests"] for p in alpha_pts) == 5
    assert sum(p["error_count"] for p in alpha_pts) == 1
    assert sum(p["cost_usd"] for p in alpha_pts) == pytest.approx(0.011)

    # tenant-beta has 1 request at 11:10 ($0.004)
    beta_resp = client.get(
        "/v1/stats/timeseries",
        headers={"Authorization": f"Bearer {stats_api_db['key_b']}"},
        params={"bucket": "minute"},
    )
    assert beta_resp.status_code == 200
    beta_pts = beta_resp.json()
    assert len(beta_pts) == 1
    assert beta_pts[0]["bucket_start"].startswith("2026-12-25T11:10:00")
    assert beta_pts[0]["requests"] == 1
    assert beta_pts[0]["cost_usd"] == pytest.approx(0.004)

    # Explicit cross-tenant query must return 403 Forbidden
    forbidden_alpha = client.get(
        "/v1/stats/timeseries",
        headers={"Authorization": f"Bearer {stats_api_db['key_a1']}"},
        params={"bucket": "minute", "tenant_id": "tenant-beta"},
    )
    assert forbidden_alpha.status_code == 403

    forbidden_beta = client.get(
        "/v1/stats/timeseries",
        headers={"Authorization": f"Bearer {stats_api_db['key_b']}"},
        params={"bucket": "hour", "tenant_id": "tenant-alpha"},
    )
    assert forbidden_beta.status_code == 403


def test_live_chat_increments_key_requests_cost_and_throttled_count(stats_api_db):
    """Live /v1/chat calls + 429 throttling are reflected accurately in GET /v1/stats/keys."""
    session = stats_api_db["session"]
    rec, fresh_key = create_api_key(session, name="live-limited", rate_limit=2, tenant_id="tenant-live")

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {fresh_key}"}
    payload = {"messages": [{"role": "user", "content": "one two"}], "temperature": 0.5}

    assert client.post("/v1/chat", headers=headers, json=payload).status_code == 200
    assert client.post("/v1/chat", headers=headers, json=payload).status_code == 200
    assert client.post("/v1/chat", headers=headers, json=payload).status_code == 429

    resp = client.get("/v1/stats/keys", headers=headers)
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 1
    assert items[0]["key_id"] == rec.id
    assert items[0]["requests"] == 2
    assert items[0]["throttled_count"] == 1
    assert items[0]["cost_usd"] > 0
