"""
Day 47 — Dashboard Part 1 Tests

Verifies:
1. GET /dashboard serves static/dashboard.html with HTTP 200 and text/html.
2. GET /static/dashboard.css serves static/dashboard.css with HTTP 200 and CSS content.
3. Dashboard HTML wires summary cards, Chart.js timeseries canvas, request ID search, and loading/error UI.
4. No secrets or raw user prompts are embedded in dashboard assets or returned by /v1/requests.
5. Backend endpoints powering the dashboard (/v1/stats/summary, /v1/stats/timeseries, /v1/requests?request_id=...)
   return accurate live data after /v1/chat requests.
"""

from datetime import UTC
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_api_key
from app.db import Base, get_db, init_db
from app.main import app, get_provider, get_rate_limiter
from app.providers.mock import MockProvider
from app.ratelimit import InMemoryRateLimiter


@pytest.fixture
def dashboard_db():
    """Isolated SQLite DB + MockProvider + InMemoryRateLimiter for dashboard data tests."""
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

    yield session

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_dashboard_html_and_css_served():
    """GET /dashboard and /static/dashboard.css serve the dashboard assets cleanly."""
    client = TestClient(app)

    html_resp = client.get("/dashboard")
    assert html_resp.status_code == 200
    assert "text/html" in html_resp.headers["content-type"]

    html = html_resp.text
    # Summary cards
    for elem_id in ("card-requests", "card-errors", "card-cache-rate", "card-cost"):
        assert elem_id in html
    # Chart.js + timeseries canvas + Day 48 provider p95 latency bar chart
    assert "chart.umd.min.js" in html
    assert "volume-chart" in html
    assert "latency-chart" in html
    assert "latency-status" in html
    assert "/v1/stats/summary" in html
    assert "/v1/stats/timeseries" in html
    assert "/v1/stats/providers" in html
    assert "/v1/stats/keys" in html
    # Day 48 API key table, time-range selector, and 10s auto-refresh + guards
    assert "keys-tbody" in html
    assert "keys-status" in html
    assert "time-range-select" in html
    assert "auto-refresh-toggle" in html
    assert "AUTO_REFRESH_MS = 10000" in html
    assert "isRefreshing" in html
    assert "destroyChartSafely" in html
    # Request ID search + error/loading elements
    assert "request-id-input" in html
    assert "global-error" in html
    assert "chart-status" in html
    assert "requests-status" in html

    css_resp = client.get("/static/dashboard.css")
    assert css_resp.status_code == 200
    assert "text/css" in css_resp.headers["content-type"]
    assert ".cards-grid" in css_resp.text
    assert ".charts-grid" in css_resp.text


def test_dashboard_assets_contain_no_secrets():
    """Static dashboard files must never embed hardcoded API keys or admin secrets."""
    html = Path("static/dashboard.html").read_text(encoding="utf-8")
    css = Path("static/dashboard.css").read_text(encoding="utf-8")

    for secret_marker in ("modelmux-admin-secret", "GEMINI_API_KEY", "GROQ_API_KEY"):
        assert secret_marker not in html
        assert secret_marker not in css


def test_dashboard_backing_apis_and_request_id_filter(dashboard_db):
    """Live /v1/chat requests flow into /v1/stats/summary, /v1/stats/timeseries, and /v1/requests?request_id=..."""
    _, api_key = create_api_key(dashboard_db, name="dash-user", rate_limit=100, tenant_id="tenant-dash")
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}

    r1 = client.post(
        "/v1/chat",
        headers={**headers, "X-Request-Id": "req_dash_001"},
        json={"messages": [{"role": "user", "content": "Confidential prompt alpha"}], "temperature": 0.5},
    )
    assert r1.status_code == 200

    r2 = client.post(
        "/v1/chat",
        headers={**headers, "X-Request-Id": "req_dash_002"},
        json={"messages": [{"role": "user", "content": "Confidential prompt beta"}], "temperature": 0.5},
    )
    assert r2.status_code == 200

    # Summary cards data
    summary = client.get("/v1/stats/summary", headers=headers)
    assert summary.status_code == 200
    s_data = summary.json()
    assert s_data["total_requests"] == 2
    assert s_data["error_count"] == 0
    assert s_data["total_cost_usd"] > 0

    # Chart.js timeseries data
    ts = client.get("/v1/stats/timeseries", headers=headers, params={"bucket": "hour"})
    assert ts.status_code == 200
    points = ts.json()
    assert len(points) == 1
    assert points[0]["requests"] == 2

    # Request ID search returns sanitized metadata only (no prompt text or API key)
    filtered = client.get("/v1/requests", headers=headers, params={"request_id": "req_dash_001"})
    assert filtered.status_code == 200
    rows = filtered.json()
    assert len(rows) == 1
    assert rows[0]["request_id"] == "req_dash_001"
    serialized = str(rows[0])
    assert "Confidential prompt" not in serialized
    assert api_key not in serialized


def test_dashboard_day48_provider_latency_key_table_and_time_filters(dashboard_db):
    """Verify /v1/stats/providers, /v1/stats/keys, and time-range filtering for Day 48 views."""
    from datetime import datetime, timedelta

    rec, api_key = create_api_key(dashboard_db, name="dash-d48", rate_limit=50, tenant_id="tenant-d48")
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_key}"}

    r = client.post(
        "/v1/chat",
        headers=headers,
        json={"messages": [{"role": "user", "content": "Measure latency and cost"}], "temperature": 0.5},
    )
    assert r.status_code == 200

    now = datetime.now(UTC)
    params = {
        "from": (now - timedelta(minutes=15)).isoformat(),
        "to": (now + timedelta(minutes=1)).isoformat(),
    }

    # Provider p95 latency bar chart API
    prov_resp = client.get("/v1/stats/providers", headers=headers, params=params)
    assert prov_resp.status_code == 200
    prov_items = prov_resp.json()
    assert len(prov_items) == 1
    assert prov_items[0]["provider"] == "mock"
    assert prov_items[0]["requests"] == 1
    assert prov_items[0]["p95_ms"] >= 0

    # Key cost & usage table API
    keys_resp = client.get("/v1/stats/keys", headers=headers, params=params)
    assert keys_resp.status_code == 200
    key_items = keys_resp.json()
    assert len(key_items) == 1
    assert key_items[0]["key_id"] == rec.id
    assert key_items[0]["requests"] == 1
    assert key_items[0]["throttled_count"] == 0
    assert key_items[0]["cost_usd"] > 0

    # Future window returns empty lists cleanly across all Day 48 endpoints
    future_params = {"from": (now + timedelta(days=1)).isoformat()}
    assert client.get("/v1/stats/providers", headers=headers, params=future_params).json() == []
    assert client.get("/v1/stats/timeseries", headers=headers, params=future_params).json() == []
    future_keys = client.get("/v1/stats/keys", headers=headers, params=future_params).json()
    assert len(future_keys) == 1
    assert future_keys[0]["requests"] == 0
    assert future_keys[0]["cost_usd"] == 0.0
