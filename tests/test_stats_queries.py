"""
Day 43 — Totals, Error Rate, and Time-Range Aggregate Query Tests

Tests SQLAlchemy aggregate queries in app/stats/queries.py against a known dataset:
1. Overall total requests, error count, error rate, and total cost match manual counts.
2. GROUP BY provider aggregates match manual per-provider counts.
3. Time-range filtering (start_time / end_time) slices the dataset accurately.
4. Tenant filtering and empty-database edge cases return safe zeroes.
5. Invalid time range (start_time > end_time) raises ValueError.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, RequestLog, init_db
from app.stats.queries import get_request_totals, get_totals_by_provider


@pytest.fixture
def stats_db() -> Session:
    """Isolated in-memory SQLite DB seeded with a known 6-row dataset across 3 hours."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(target_engine=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()

    base = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)

    # Known dataset (6 rows):
    # - 4 successes, 2 failures -> error_rate = 2/6
    # - costs: 0.001 + 0.002 + 0.0 + 0.003 + 0.0 + 0.004 = 0.010
    rows = [
        RequestLog(
            request_id="r1",
            tenant_id="tenant-a",
            created_at=base - timedelta(hours=2),  # 08:00 UTC
            provider="groq",
            model="openai/gpt-oss-20b",
            status="success",
            latency_ms=100,
            tokens_in=100,
            tokens_out=200,
            cost_usd=0.001,
        ),
        RequestLog(
            request_id="r2",
            tenant_id="tenant-a",
            created_at=base - timedelta(hours=1),  # 09:00 UTC
            provider="groq",
            model="openai/gpt-oss-20b",
            status="ProviderTimeout",
            latency_ms=5000,
            tokens_in=50,
            tokens_out=0,
            cost_usd=0.0,
        ),
        RequestLog(
            request_id="r3",
            tenant_id="tenant-a",
            created_at=base,  # 10:00 UTC
            provider="gemini",
            model="gemini-3.5-flash-lite",
            status="success",
            latency_ms=250,
            tokens_in=200,
            tokens_out=300,
            cost_usd=0.002,
        ),
        RequestLog(
            request_id="r4",
            tenant_id="tenant-b",
            created_at=base + timedelta(minutes=30),  # 10:30 UTC
            provider="gemini",
            model="gemini-3.5-flash-lite",
            status="ProviderError",
            latency_ms=120,
            tokens_in=40,
            tokens_out=0,
            cost_usd=0.0,
        ),
        RequestLog(
            request_id="r5",
            tenant_id="tenant-b",
            created_at=base + timedelta(hours=1),  # 11:00 UTC
            provider="mock",
            model="mock-1",
            status="success",
            latency_ms=10,
            tokens_in=10,
            tokens_out=10,
            cost_usd=0.003,
        ),
        RequestLog(
            request_id="r6",
            tenant_id="tenant-b",
            created_at=base + timedelta(hours=2),  # 12:00 UTC
            provider="groq",
            model="openai/gpt-oss-120b",
            status="success",
            latency_ms=180,
            tokens_in=400,
            tokens_out=500,
            cost_usd=0.004,
        ),
    ]
    session.add_all(rows)
    session.commit()

    yield session

    session.close()
    Base.metadata.drop_all(bind=engine)


def test_overall_totals_match_manual_count(stats_db):
    """Total requests=6, errors=2, error_rate=2/6, total_cost_usd=0.01."""
    totals = get_request_totals(stats_db)

    assert totals.total_requests == 6
    assert totals.error_count == 2
    assert totals.error_rate == pytest.approx(2 / 6)
    assert totals.total_cost_usd == pytest.approx(0.01)


def test_totals_grouped_by_provider_match_manual_count(stats_db):
    """GROUP BY provider returns exact counts, error rates, and costs per provider."""
    by_provider = {p.provider: p for p in get_totals_by_provider(stats_db)}

    assert set(by_provider.keys()) == {"gemini", "groq", "mock"}

    # gemini: 2 requests (r3 success $0.002, r4 error $0.0)
    assert by_provider["gemini"].total_requests == 2
    assert by_provider["gemini"].error_count == 1
    assert by_provider["gemini"].error_rate == pytest.approx(0.5)
    assert by_provider["gemini"].total_cost_usd == pytest.approx(0.002)

    # groq: 3 requests (r1 success $0.001, r2 error $0.0, r6 success $0.004)
    assert by_provider["groq"].total_requests == 3
    assert by_provider["groq"].error_count == 1
    assert by_provider["groq"].error_rate == pytest.approx(1 / 3)
    assert by_provider["groq"].total_cost_usd == pytest.approx(0.005)

    # mock: 1 request (r5 success $0.003)
    assert by_provider["mock"].total_requests == 1
    assert by_provider["mock"].error_count == 0
    assert by_provider["mock"].error_rate == 0.0
    assert by_provider["mock"].total_cost_usd == pytest.approx(0.003)


def test_time_range_filter_slices_dataset_accurately(stats_db):
    """Filtering [09:00 UTC, 11:00 UTC] includes r2, r3, r4, r5 only."""
    start = datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 18, 11, 0, 0, tzinfo=timezone.utc)

    totals = get_request_totals(stats_db, start_time=start, end_time=end)
    # r2 (err, 0), r3 (ok, 0.002), r4 (err, 0), r5 (ok, 0.003) -> 4 reqs, 2 errs, $0.005
    assert totals.total_requests == 4
    assert totals.error_count == 2
    assert totals.error_rate == pytest.approx(0.5)
    assert totals.total_cost_usd == pytest.approx(0.005)

    by_provider = {p.provider: p for p in get_totals_by_provider(stats_db, start_time=start, end_time=end)}
    assert by_provider["groq"].total_requests == 1
    assert by_provider["groq"].error_rate == 1.0
    assert by_provider["gemini"].total_requests == 2
    assert by_provider["mock"].total_requests == 1


def test_tenant_filter_and_empty_range_return_safe_zeroes(stats_db):
    """Tenant filter isolates counts; empty window returns zeroes without ZeroDivisionError."""
    tenant_a = get_request_totals(stats_db, tenant_id="tenant-a")
    assert tenant_a.total_requests == 3
    assert tenant_a.error_count == 1
    assert tenant_a.error_rate == pytest.approx(1 / 3)
    assert tenant_a.total_cost_usd == pytest.approx(0.003)

    future = datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    empty = get_request_totals(stats_db, start_time=future)
    assert empty.total_requests == 0
    assert empty.error_count == 0
    assert empty.error_rate == 0.0
    assert empty.total_cost_usd == 0.0
    assert get_totals_by_provider(stats_db, start_time=future) == []


def test_invalid_time_range_raises_value_error(stats_db):
    """start_time after end_time fails loudly with ValueError."""
    t1 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError):
        get_request_totals(stats_db, start_time=t1, end_time=t2)
    with pytest.raises(ValueError):
        get_totals_by_provider(stats_db, start_time=t1, end_time=t2)
