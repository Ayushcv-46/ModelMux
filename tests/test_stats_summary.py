"""
Day 45 — Summary Endpoint Tests (GET /v1/stats/summary)

Verifies:
1. Returns total_requests, error_count, error_rate, cache_hits, cache_hit_rate, and total_cost_usd.
2. Accepts `from` and `to` query parameters and filters aggregates accurately.
3. Validates `from` / `to` via Pydantic (bad timestamps and from > to return HTTP 422).
4. Handles empty windows cleanly with zero rates and zero cost.
5. Scopes summary metrics to the authenticated tenant when an API key is provided.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_api_key
from app.db import Base, RequestLog, get_db, init_db
from app.main import app
from app.schemas import StatsSummaryResponse


@pytest.fixture
def summary_db():
    """Isolated SQLite DB seeded with a deterministic 5-row dataset."""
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

    base = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    # 5 rows total:
    # - tenant-a (3 rows): 1 miss ($0.002), 1 cache hit ($0.0), 1 error ($0.0)
    # - tenant-b (2 rows): 1 miss ($0.003), 1 cache hit ($0.0)
    # Overall: 5 requests, 1 error (rate=0.2), 2 cache hits (rate=0.4), cost=0.005
    rows = [
        RequestLog(
            request_id="s1",
            tenant_id="tenant-a",
            created_at=base - timedelta(hours=2),  # 10:00 UTC
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=120,
            cache_hit=False,
            cost_usd=0.002,
        ),
        RequestLog(
            request_id="s2",
            tenant_id="tenant-a",
            created_at=base - timedelta(hours=1),  # 11:00 UTC
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=2,
            cache_hit=True,
            cost_usd=0.0,
        ),
        RequestLog(
            request_id="s3",
            tenant_id="tenant-a",
            created_at=base,  # 12:00 UTC
            provider="gemini",
            model="gemini-3.5-flash-lite",
            status="ProviderTimeout",
            latency_ms=5000,
            cache_hit=False,
            cost_usd=0.0,
        ),
        RequestLog(
            request_id="s4",
            tenant_id="tenant-b",
            created_at=base + timedelta(minutes=30),  # 12:30 UTC
            provider="mock",
            model="mock-1",
            status="success",
            latency_ms=15,
            cache_hit=False,
            cost_usd=0.003,
        ),
        RequestLog(
            request_id="s5",
            tenant_id="tenant-b",
            created_at=base + timedelta(hours=1),  # 13:00 UTC
            provider="mock",
            model="mock-1",
            status="success",
            latency_ms=1,
            cache_hit=True,
            cost_usd=0.0,
        ),
    ]
    session.add_all(rows)
    session.commit()

    yield session

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_summary_endpoint_returns_all_totals_and_rates(summary_db):
    """GET /v1/stats/summary returns totals, error rate, cache hit rate, and total cost."""
    client = TestClient(app)
    resp = client.get("/v1/stats/summary")
    assert resp.status_code == 200

    parsed = StatsSummaryResponse(**resp.json())
    assert parsed.total_requests == 5
    assert parsed.error_count == 1
    assert parsed.error_rate == pytest.approx(0.2)
    assert parsed.cache_hits == 2
    assert parsed.cache_hit_rate == pytest.approx(0.4)
    assert parsed.total_cost_usd == pytest.approx(0.005)
    assert parsed.window_start is None
    assert parsed.window_end is None


def test_summary_endpoint_filters_by_from_and_to_params(summary_db):
    """`from` and `to` query parameters slice the summary metrics to the requested UTC window."""
    client = TestClient(app)
    resp = client.get(
        "/v1/stats/summary",
        params={
            "from": "2026-12-24T11:00:00Z",
            "to": "2026-12-24T12:30:00Z",
        },
    )
    assert resp.status_code == 200
    data = resp.json()

    # Window [11:00, 12:30] covers s2 (hit, $0), s3 (err, $0), s4 (miss, $0.003)
    assert data["total_requests"] == 3
    assert data["error_count"] == 1
    assert data["error_rate"] == pytest.approx(1 / 3)
    assert data["cache_hits"] == 1
    assert data["cache_hit_rate"] == pytest.approx(1 / 3)
    assert data["total_cost_usd"] == pytest.approx(0.003)
    assert data["window_start"] is not None
    assert data["window_end"] is not None


def test_summary_endpoint_pydantic_validation_errors(summary_db):
    """Invalid datetimes or from > to return HTTP 422."""
    client = TestClient(app)

    bad_date = client.get("/v1/stats/summary", params={"from": "not-a-timestamp"})
    assert bad_date.status_code == 422

    inverted_range = client.get(
        "/v1/stats/summary",
        params={
            "from": "2026-12-24T14:00:00Z",
            "to": "2026-12-24T10:00:00Z",
        },
    )
    assert inverted_range.status_code == 422


def test_summary_endpoint_empty_window_and_tenant_scoping(summary_db):
    """Empty windows return zeroes; authenticated API keys are strictly scoped to their tenant."""
    _, key_a = create_api_key(summary_db, name="key-a", tenant_id="tenant-a")
    client = TestClient(app)

    # Empty window -> safe zeroes
    empty_resp = client.get("/v1/stats/summary", params={"from": "2030-01-01T00:00:00Z"})
    assert empty_resp.status_code == 200
    empty = empty_resp.json()
    assert empty["total_requests"] == 0
    assert empty["error_rate"] == 0.0
    assert empty["cache_hit_rate"] == 0.0
    assert empty["total_cost_usd"] == 0.0

    # Authenticated as tenant-a -> ignores ?tenant_id=tenant-b and returns tenant-a only
    scoped_resp = client.get(
        "/v1/stats/summary",
        headers={"Authorization": f"Bearer {key_a}"},
        params={"tenant_id": "tenant-b"},
    )
    assert scoped_resp.status_code == 200
    scoped = scoped_resp.json()
    assert scoped["total_requests"] == 3
    assert scoped["error_count"] == 1
    assert scoped["cache_hits"] == 1
    assert scoped["cache_hit_rate"] == pytest.approx(1 / 3)
    assert scoped["total_cost_usd"] == pytest.approx(0.002)
