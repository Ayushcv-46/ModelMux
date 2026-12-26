"""
Day 49 — Circuit Breaker State & Recent Fallback Events Tests

Verifies:
1. GET /v1/stats/breakers enforces auth (401 unauth/invalid, 403 revoked/cross-tenant).
2. Reading breaker state is non-mutating and never consumes recovery probes or mutates registry.
3. Mock provider failure transitions CLOSED -> OPEN -> HALF_OPEN -> CLOSED cleanly.
4. Fallback event extraction distinguishes retries (A->A) from fallbacks (A->B), orders newest-first,
   caps at 20 events, sanitizes errors on read, and enforces tenant isolation.
5. Dashboard HTML/CSS includes breaker badges, fallback events table, and 10s refresh integration.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_api_key
from app.db import Base, RequestLog, get_db, init_db
from app.errors import ProviderError
from app.main import app, get_rate_limiter
from app.ratelimit import InMemoryRateLimiter
from app.reliability import circuit_breaker as cb_mod
from app.reliability.circuit_breaker import CircuitState, get_circuit_breaker

ADMIN_HEADERS = {"X-Admin-Secret": "modelmux-admin-secret-dev"}


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def breakers_db():
    """Isolated SQLite DB with keys across two tenants."""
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
    app.dependency_overrides[get_rate_limiter] = lambda: in_mem_limiter

    _, key_a = create_api_key(session, name="br-a", rate_limit=100, tenant_id="tenant-a")
    _, key_b = create_api_key(session, name="br-b", rate_limit=100, tenant_id="tenant-b")
    rev_rec, key_revoked = create_api_key(session, name="br-rev", rate_limit=100, tenant_id="tenant-b")
    rev_rec.active = False
    session.commit()

    yield session, key_a, key_b, key_revoked

    session.close()
    Base.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()


def test_breakers_endpoint_requires_auth_and_blocks_cross_tenant(breakers_db):
    """401 when missing/invalid creds, 403 for revoked keys and cross-tenant requests."""
    _, key_a, _, key_revoked = breakers_db
    client = TestClient(app)

    assert client.get("/v1/stats/breakers").status_code == 401
    assert client.get("/v1/stats/breakers", headers={"Authorization": "Bearer mm_invalid"}).status_code == 401
    assert client.get("/v1/stats/breakers", headers={"X-Admin-Secret": "wrong"}).status_code == 401
    assert client.get("/v1/stats/breakers", headers={"Authorization": f"Bearer {key_revoked}"}).status_code == 403
    assert (
        client.get(
            "/v1/stats/breakers",
            headers={"Authorization": f"Bearer {key_a}"},
            params={"tenant_id": "tenant-b"},
        ).status_code
        == 403
    )


def test_breaker_reads_are_non_mutating_and_preserve_recovery_probe(breakers_db):
    """
    Reading GET /v1/stats/breakers:
    - Shows CLOSED -> OPEN -> HALF_OPEN -> CLOSED accurately.
    - Does NOT mutate internal `_state` or reset `_half_open_probe_in_flight`.
    - Does NOT consume the single HALF_OPEN trial probe.
    - Does NOT register uninitialized providers into `_CIRCUIT_BREAKERS`.
    """
    client = TestClient(app)
    clock = FakeClock(100.0)
    cb = get_circuit_breaker("mock", failure_threshold=2, recovery_timeout=30.0, clock_fn=clock)

    # Initial read: mock closed, groq/gemini/ollama reported closed without polluting registry
    r0 = client.get("/v1/stats/breakers", headers=ADMIN_HEADERS)
    assert r0.status_code == 200
    body0 = r0.json()
    assert body0["scope"] == "per_worker_in_memory"
    assert "not shared" in body0["note"].lower()
    assert set(cb_mod._CIRCUIT_BREAKERS.keys()) == {"mock"}

    by_name0 = {b["provider"]: b for b in body0["breakers"]}
    assert by_name0["mock"]["state"] == "closed"
    assert by_name0["groq"]["state"] == "closed"

    # Trigger 2 failures -> OPEN
    cb.record_failure(ProviderError("mock 500", provider="mock", status_code=502))
    cb.record_failure(ProviderError("mock 500", provider="mock", status_code=502))
    r_open = client.get("/v1/stats/breakers", headers=ADMIN_HEADERS).json()
    mock_open = {b["provider"]: b for b in r_open["breakers"]}["mock"]
    assert mock_open["state"] == "open"
    assert mock_open["failure_count"] == 2
    assert mock_open["cooldown_remaining_seconds"] == pytest.approx(30.0)

    # Advance past cool-down: endpoint reports HALF_OPEN WITHOUT mutating cb._state
    clock.advance(31.0)
    r_half = client.get("/v1/stats/breakers", headers=ADMIN_HEADERS).json()
    mock_half = {b["provider"]: b for b in r_half["breakers"]}["mock"]
    assert mock_half["state"] == "half_open"
    assert mock_half["probe_in_flight"] is False
    assert cb._state == CircuitState.OPEN  # internal state untouched by read

    # Actual probe granted; reading endpoint does NOT reset probe flag
    assert cb.allow() is True
    assert cb._half_open_probe_in_flight is True
    r_probe = client.get("/v1/stats/breakers", headers=ADMIN_HEADERS).json()
    mock_probe = {b["provider"]: b for b in r_probe["breakers"]}["mock"]
    assert mock_probe["state"] == "half_open"
    assert mock_probe["probe_in_flight"] is True
    assert cb.allow() is False  # second concurrent probe still blocked

    # Trial succeeds -> CLOSED
    cb.record_success()
    r_closed = client.get("/v1/stats/breakers", headers=ADMIN_HEADERS).json()
    mock_closed = {b["provider"]: b for b in r_closed["breakers"]}["mock"]
    assert mock_closed["state"] == "closed"
    assert mock_closed["failure_count"] == 0


def test_fallback_events_distinguish_retries_limit_20_sanitize_and_isolate(breakers_db):
    """
    Verifies:
    - Retries (same provider) produce zero fallback events.
    - Multi-hop fallback (mock_a -> mock_b -> mock_c) produces 2 events.
    - Strictly capped at 20 most recent events in descending timestamp order.
    - Secrets in legacy attempt error strings are scrubbed on read.
    - Tenant isolation: tenant-a sees only tenant-a; tenant-b sees only tenant-b; admin sees global.
    """
    session, key_a, key_b, _ = breakers_db
    base = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    # Retry-only request on tenant-a -> MUST NOT appear in fallback_events
    session.add(
        RequestLog(
            request_id="req_retry_only",
            tenant_id="tenant-a",
            created_at=base + timedelta(minutes=100),
            provider="mock_a",
            model="mock-1",
            status="ProviderError",
            latency_ms=50,
            attempts=[
                {"attempt": 1, "provider": "mock_a", "status": 502, "duration_ms": 10, "error": "fail 1"},
                {"attempt": 2, "provider": "mock_a", "status": 502, "duration_ms": 10, "error": "fail 2"},
                {"attempt": 3, "provider": "mock_a", "status": 502, "duration_ms": 10, "error": "fail 3"},
            ],
        )
    )

    # Seed 24 fallback requests for tenant-a (oldest i=1 .. newest i=24)
    for i in range(1, 25):
        session.add(
            RequestLog(
                request_id=f"req_a_{i:02d}",
                tenant_id="tenant-a",
                created_at=base + timedelta(seconds=i),
                provider="mock_b",
                model="mock-1",
                status="success",
                latency_ms=20,
                attempts=[
                    {
                        "attempt": 1,
                        "provider": "mock_a",
                        "status": 502,
                        "duration_ms": 5,
                        "error": f"Upstream Bearer gsk_secret_token_{i:02d} key=AIzaSyLegacySecretKey1234567890",
                        "error_category": "ProviderError",
                    },
                    {
                        "attempt": 2,
                        "provider": "mock_b",
                        "status": 200,
                        "duration_ms": 15,
                        "error": None,
                        "error_category": None,
                    },
                ],
            )
        )

    # Seed 1 multi-hop fallback request for tenant-b (newest overall)
    session.add(
        RequestLog(
            request_id="req_b_multi",
            tenant_id="tenant-b",
            created_at=base + timedelta(seconds=50),
            provider="mock_c",
            model="mock-1",
            status="success",
            latency_ms=30,
            attempts=[
                {"attempt": 1, "provider": "mock_a", "status": 504, "duration_ms": 10, "error": "timeout"},
                {"attempt": 2, "provider": "mock_b", "status": 502, "duration_ms": 10, "error": "502"},
                {"attempt": 3, "provider": "mock_c", "status": 200, "duration_ms": 10, "error": None},
            ],
        )
    )
    session.commit()

    client = TestClient(app)

    # Admin global view: exactly 20 events (2 from req_b_multi, then req_a_24 down to req_a_07)
    admin_events = client.get("/v1/stats/breakers", headers=ADMIN_HEADERS).json()["fallback_events"]
    assert len(admin_events) == 20
    assert all(ev["request_id"] != "req_retry_only" for ev in admin_events)
    assert admin_events[0]["request_id"] == "req_b_multi"
    assert admin_events[0]["from_provider"] == "mock_b"
    assert admin_events[0]["to_provider"] == "mock_c"
    assert admin_events[1]["request_id"] == "req_b_multi"
    assert admin_events[1]["from_provider"] == "mock_a"
    assert admin_events[1]["to_provider"] == "mock_b"
    assert admin_events[2]["request_id"] == "req_a_24"
    assert admin_events[-1]["request_id"] == "req_a_07"

    # Legacy secrets scrubbed on read
    serialized = str(admin_events)
    assert "gsk_secret_token_" not in serialized
    assert "AIzaSyLegacySecretKey1234567890" not in serialized
    assert "[REDACTED" in admin_events[2]["error_reason"]

    # Tenant-b sees only its 2 fallback events from req_b_multi
    beta_events = client.get(
        "/v1/stats/breakers",
        headers={"Authorization": f"Bearer {key_b}"},
    ).json()["fallback_events"]
    assert len(beta_events) == 2
    assert all(ev["request_id"] == "req_b_multi" for ev in beta_events)

    # Tenant-a sees 20 events, all from tenant-a (none from req_b_multi)
    alpha_events = client.get(
        "/v1/stats/breakers",
        headers={"Authorization": f"Bearer {key_a}"},
    ).json()["fallback_events"]
    assert len(alpha_events) == 20
    assert all(ev["request_id"].startswith("req_a_") for ev in alpha_events)


def test_dashboard_includes_day49_breakers_and_fallbacks():
    """Dashboard HTML/CSS wires breaker state badges, fallback table, and 10s refresh integration."""
    client = TestClient(app)
    html = client.get("/dashboard").text
    css = client.get("/static/dashboard.css").text

    for marker in (
        "breakers-list",
        "breakers-status",
        "fallbacks-tbody",
        "fallbacks-status",
        "/v1/stats/breakers",
        "loadBreakers()",
        "HALF-OPEN",
        "OPEN",
        "CLOSED",
    ):
        assert marker in html

    assert ".breakers-grid" in css
    assert ".breaker-card" in css
