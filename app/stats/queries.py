"""
Database Aggregate Queries for Request Totals, Error Rates, and Latency Percentiles (Days 43 & 44).

Computes total requests, estimated total cost, error rate, and p50/p95/p99 latency
percentiles across all requests or grouped by provider, with optional UTC time-range
and tenant filtering.

Latency Percentile Policy (Day 44):
- Method: Python stdlib `statistics.quantiles(..., n=100, method="inclusive")`
  (linear interpolation bounded within [min, max]; single-sample groups return
  the sole value for p50, p95, and p99; empty groups return None / empty list).
- Scope: By default, BOTH cached (`cache_hit=True`) and failed (`status != "success"`)
  requests are included so percentiles reflect observed end-to-end gateway latency
  and sample_count matches `get_totals_by_provider` counts. Callers may opt out via
  `include_cached=False` or `include_errors=False`.
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timezone
import statistics

from pydantic import BaseModel
from sqlalchemy import case, func
from sqlalchemy.orm import Query, Session

from app.db import RequestLog


class RequestTotals(BaseModel):
    """Aggregate totals across matching RequestLog rows."""

    total_requests: int
    error_count: int
    error_rate: float
    cache_hits: int = 0
    cache_hit_rate: float = 0.0
    total_cost_usd: float


class ProviderTotals(BaseModel):
    """Aggregate totals grouped by provider."""

    provider: str
    total_requests: int
    error_count: int
    error_rate: float
    total_cost_usd: float


class ProviderLatencyPercentiles(BaseModel):
    """Latency percentiles (p50/p95/p99 in ms) and sample metadata per provider."""

    provider: str
    sample_count: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    method: str = "inclusive"
    window_start: datetime | None = None
    window_end: datetime | None = None


def _normalize_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    return dt


def _apply_filters(
    query: Query,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
) -> Query:
    """Apply optional time-range and tenant filters to a RequestLog aggregate query."""
    start_utc = _normalize_utc(start_time)
    end_utc = _normalize_utc(end_time)

    if start_utc is not None and end_utc is not None and start_utc > end_utc:
        raise ValueError("start_time must be less than or equal to end_time.")

    if start_utc is not None:
        query = query.filter(RequestLog.created_at >= start_utc)
    if end_utc is not None:
        query = query.filter(RequestLog.created_at <= end_utc)
    if tenant_id is not None and tenant_id.strip():
        query = query.filter(RequestLog.tenant_id == tenant_id.strip())

    return query


def _error_count_expr():
    return func.coalesce(func.sum(case((RequestLog.status != "success", 1), else_=0)), 0)


def _cache_hits_expr():
    return func.coalesce(func.sum(case((RequestLog.cache_hit.is_(True), 1), else_=0)), 0)


def get_request_totals(
    db: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
) -> RequestTotals:
    """Return total requests, error count/rate, cache hits/rate, and total estimated cost in USD."""
    query = db.query(
        func.count(RequestLog.id).label("total_requests"),
        _error_count_expr().label("error_count"),
        _cache_hits_expr().label("cache_hits"),
        func.coalesce(func.sum(RequestLog.cost_usd), 0.0).label("total_cost_usd"),
    )
    query = _apply_filters(query, start_time=start_time, end_time=end_time, tenant_id=tenant_id)
    row = query.one()

    total_requests = int(row.total_requests or 0)
    error_count = int(row.error_count or 0)
    cache_hits = int(row.cache_hits or 0)
    error_rate = (error_count / total_requests) if total_requests > 0 else 0.0
    cache_hit_rate = (cache_hits / total_requests) if total_requests > 0 else 0.0
    total_cost_usd = round(float(row.total_cost_usd or 0.0), 10)

    return RequestTotals(
        total_requests=total_requests,
        error_count=error_count,
        error_rate=error_rate,
        cache_hits=cache_hits,
        cache_hit_rate=cache_hit_rate,
        total_cost_usd=total_cost_usd,
    )


def get_totals_by_provider(
    db: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
) -> list[ProviderTotals]:
    """Return total requests, error count/rate, and cost grouped by provider."""
    query = db.query(
        RequestLog.provider.label("provider"),
        func.count(RequestLog.id).label("total_requests"),
        _error_count_expr().label("error_count"),
        func.coalesce(func.sum(RequestLog.cost_usd), 0.0).label("total_cost_usd"),
    )
    query = _apply_filters(query, start_time=start_time, end_time=end_time, tenant_id=tenant_id)
    rows = query.group_by(RequestLog.provider).order_by(RequestLog.provider.asc()).all()

    results: list[ProviderTotals] = []
    for row in rows:
        total_requests = int(row.total_requests or 0)
        error_count = int(row.error_count or 0)
        error_rate = (error_count / total_requests) if total_requests > 0 else 0.0
        total_cost_usd = round(float(row.total_cost_usd or 0.0), 10)
        results.append(
            ProviderTotals(
                provider=row.provider,
                total_requests=total_requests,
                error_count=error_count,
                error_rate=error_rate,
                total_cost_usd=total_cost_usd,
            )
        )
    return results


def compute_latency_percentiles(
    latencies: Sequence[int | float],
) -> tuple[float, float, float] | None:
    """
    Compute (p50, p95, p99) from a sequence of latencies in milliseconds.

    Uses `statistics.quantiles(..., n=100, method="inclusive")`:
    - Empty input returns None.
    - Single value [x] returns (float(x), float(x), float(x)).
    - 2+ values return the 50th, 95th, and 99th inclusive quantiles rounded to 4 decimals.
    """
    if not latencies:
        return None
    if len(latencies) == 1:
        val = round(float(latencies[0]), 4)
        return val, val, val

    cuts = statistics.quantiles(latencies, n=100, method="inclusive")
    return round(cuts[49], 4), round(cuts[94], 4), round(cuts[98], 4)


def get_provider_latency_percentiles(
    db: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
    include_cached: bool = True,
    include_errors: bool = True,
) -> list[ProviderLatencyPercentiles]:
    """
    Fetch latencies grouped by provider and compute p50/p95/p99 in milliseconds.

    Reuses `_apply_filters` for UTC time-range validation/filtering and tenant scoping.
    Includes cached (`cache_hit=True`) and failed (`status != "success"`) requests by
    default so sample counts align with `get_totals_by_provider`.
    """
    start_utc = _normalize_utc(start_time)
    end_utc = _normalize_utc(end_time)

    query = db.query(RequestLog.provider, RequestLog.latency_ms)
    query = _apply_filters(query, start_time=start_utc, end_time=end_utc, tenant_id=tenant_id)
    if not include_cached:
        query = query.filter(RequestLog.cache_hit.is_(False))
    if not include_errors:
        query = query.filter(RequestLog.status == "success")

    rows = query.order_by(RequestLog.provider.asc()).all()
    if not rows:
        return []

    grouped: dict[str, list[int]] = defaultdict(list)
    for provider, latency_ms in rows:
        grouped[provider].append(int(latency_ms))

    results: list[ProviderLatencyPercentiles] = []
    for provider in sorted(grouped.keys()):
        latencies = grouped[provider]
        percentiles = compute_latency_percentiles(latencies)
        if percentiles is None:
            continue
        p50, p95, p99 = percentiles
        results.append(
            ProviderLatencyPercentiles(
                provider=provider,
                sample_count=len(latencies),
                p50_ms=p50,
                p95_ms=p95,
                p99_ms=p99,
                method="inclusive",
                window_start=start_utc,
                window_end=end_utc,
            )
        )
    return results
