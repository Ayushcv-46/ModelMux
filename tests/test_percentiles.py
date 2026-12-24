"""
Day 44 — Latency Percentiles (p50, p95, p99) Unit & Query Tests

Verifies:
1. compute_latency_percentiles matches hand-calculated inclusive quantiles for known lists.
2. Empty datasets and single-request groups are handled without StatisticsError.
3. get_provider_latency_percentiles computes per-provider p50/p95/p99 and sample_count.
4. Time-range filtering, tenant isolation, and invalid time ranges behave deterministically.
5. Cached and failed requests are included by default and can be excluded via flags.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, RequestLog, init_db
from app.stats.queries import compute_latency_percentiles, get_provider_latency_percentiles


@pytest.fixture
def latency_db() -> Session:
    """Isolated in-memory SQLite DB with deterministic latencies across providers and tenants."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(target_engine=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()

    base = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)

    # groq (tenant-a): 5 requests -> [10, 20, 30, 40, 50] ms (includes 1 cache hit at 10ms, 1 error at 50ms)
    # Inclusive quantiles for [10, 20, 30, 40, 50]:
    #   p50 = 30.0, p95 = 48.0, p99 = 49.6
    groq_rows = [
        RequestLog(
            request_id="g1",
            tenant_id="tenant-a",
            created_at=base - timedelta(minutes=30),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=10,
            cache_hit=True,
        ),
        RequestLog(
            request_id="g2",
            tenant_id="tenant-a",
            created_at=base,
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=20,
        ),
        RequestLog(
            request_id="g3",
            tenant_id="tenant-a",
            created_at=base + timedelta(minutes=10),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=30,
        ),
        RequestLog(
            request_id="g4",
            tenant_id="tenant-a",
            created_at=base + timedelta(minutes=20),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=40,
        ),
        RequestLog(
            request_id="g5",
            tenant_id="tenant-a",
            created_at=base + timedelta(minutes=45),
            provider="groq",
            model="openai/gpt-oss-20b",
            status="ProviderTimeout",
            latency_ms=50,
        ),
    ]

    # gemini (tenant-a): single-request group -> [250] ms -> p50=p95=p99=250.0
    gemini_row = RequestLog(
        request_id="gem1",
        tenant_id="tenant-a",
        created_at=base + timedelta(minutes=5),
        provider="gemini",
        model="gemini-3.5-flash-lite",
        status="success",
        latency_ms=250,
    )

    # mock (tenant-b): 2 requests -> [100, 200] ms -> p50=150.0, p95=195.0, p99=199.0
    mock_rows = [
        RequestLog(
            request_id="m1",
            tenant_id="tenant-b",
            created_at=base,
            provider="mock",
            model="mock-1",
            status="success",
            latency_ms=100,
        ),
        RequestLog(
            request_id="m2",
            tenant_id="tenant-b",
            created_at=base + timedelta(minutes=15),
            provider="mock",
            model="mock-1",
            status="success",
            latency_ms=200,
        ),
    ]

    session.add_all([*groq_rows, gemini_row, *mock_rows])
    session.commit()

    yield session

    session.close()
    Base.metadata.drop_all(bind=engine)


def test_compute_latency_percentiles_known_lists_and_edge_cases():
    """Verify inclusive quantiles on known lists, single-element, and empty inputs."""
    assert compute_latency_percentiles([]) is None
    assert compute_latency_percentiles([42]) == (42.0, 42.0, 42.0)

    # [10, 20, 30, 40, 50]: pos = p * (5 - 1) -> p50=30.0, p95=40 + 0.8*10 = 48.0, p99=40 + 0.96*10 = 49.6
    assert compute_latency_percentiles([50, 10, 40, 20, 30]) == (30.0, 48.0, 49.6)

    # 0..100 (101 items): exact integers 50.0, 95.0, 99.0
    assert compute_latency_percentiles(list(range(101))) == (50.0, 95.0, 99.0)


def test_provider_latency_percentiles_per_provider_and_single_item(latency_db):
    """Per-provider percentiles return expected p50/p95/p99, sample_count, and method."""
    results = {r.provider: r for r in get_provider_latency_percentiles(latency_db)}

    assert set(results.keys()) == {"gemini", "groq", "mock"}

    groq = results["groq"]
    assert groq.sample_count == 5
    assert groq.p50_ms == 30.0
    assert groq.p95_ms == 48.0
    assert groq.p99_ms == 49.6
    assert groq.method == "inclusive"

    gemini = results["gemini"]
    assert gemini.sample_count == 1
    assert gemini.p50_ms == 250.0
    assert gemini.p95_ms == 250.0
    assert gemini.p99_ms == 250.0

    mock = results["mock"]
    assert mock.sample_count == 2
    assert mock.p50_ms == 150.0
    assert mock.p95_ms == 195.0
    assert mock.p99_ms == 199.0


def test_time_range_filtering_and_empty_dataset(latency_db):
    """Time window filters latencies accurately and records window bounds; empty window returns []."""
    base = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)
    start = base
    end = base + timedelta(minutes=20)

    # Within [10:00, 10:20]: groq has [20, 30, 40] -> p50=30.0, p95=39.0, p99=39.8
    results = {
        r.provider: r
        for r in get_provider_latency_percentiles(latency_db, start_time=start, end_time=end)
    }
    groq = results["groq"]
    assert groq.sample_count == 3
    assert groq.p50_ms == 30.0
    assert groq.p95_ms == 39.0
    assert groq.p99_ms == 39.8
    assert groq.window_start == start
    assert groq.window_end == end

    # Empty future window
    future = datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert get_provider_latency_percentiles(latency_db, start_time=future) == []


def test_tenant_isolation_and_optional_cache_error_exclusions(latency_db):
    """Tenant filter isolates providers; cached/error flags are included by default and filterable."""
    tenant_b = get_provider_latency_percentiles(latency_db, tenant_id="tenant-b")
    assert [r.provider for r in tenant_b] == ["mock"]
    assert tenant_b[0].sample_count == 2

    # Default for tenant-a groq includes cached (10ms) and error (50ms) -> 5 samples
    tenant_a_all = {
        r.provider: r for r in get_provider_latency_percentiles(latency_db, tenant_id="tenant-a")
    }
    assert tenant_a_all["groq"].sample_count == 5

    # Excluding cached and errors leaves [20, 30, 40] -> 3 samples
    tenant_a_clean = {
        r.provider: r
        for r in get_provider_latency_percentiles(
            latency_db,
            tenant_id="tenant-a",
            include_cached=False,
            include_errors=False,
        )
    }
    assert tenant_a_clean["groq"].sample_count == 3
    assert tenant_a_clean["groq"].p50_ms == 30.0
    assert tenant_a_clean["groq"].p95_ms == 39.0
    assert tenant_a_clean["groq"].p99_ms == 39.8


def test_invalid_time_range_raises_value_error(latency_db):
    """start_time > end_time raises ValueError."""
    t1 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError):
        get_provider_latency_percentiles(latency_db, start_time=t1, end_time=t2)
