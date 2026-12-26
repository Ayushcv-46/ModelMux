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
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Query, Session

from app.db import ApiKey, RequestLog
from app.reliability.sanitizer import sanitize_error_message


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


class ProviderStats(BaseModel):
    """Combined per-provider counts, error rate, latency percentiles, and cost (Day 46)."""

    provider: str
    requests: int
    error_count: int
    error_rate: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    cost_usd: float


class KeyStats(BaseModel):
    """Per-API-key request volume, throttled count, and estimated cost (Day 46)."""

    key_id: int
    name: str
    tenant_id: str | None = None
    active: bool
    rate_limit: int
    requests: int
    throttled_count: int
    cost_usd: float


class TimeSeriesPoint(BaseModel):
    """Time-bucketed request volume, errors, cache hits, and cost (Day 46)."""

    bucket_start: datetime
    requests: int
    error_count: int
    cache_hits: int
    cost_usd: float


TimeBucket = Literal["minute", "hour"]


def get_provider_stats(
    db: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
) -> list[ProviderStats]:
    """Return per-provider requests, error rate, p50/p95/p99 latency, and cost."""
    totals = get_totals_by_provider(
        db=db,
        start_time=start_time,
        end_time=end_time,
        tenant_id=tenant_id,
    )
    if not totals:
        return []

    percentiles_map = {
        p.provider: p
        for p in get_provider_latency_percentiles(
            db=db,
            start_time=start_time,
            end_time=end_time,
            tenant_id=tenant_id,
        )
    }

    results: list[ProviderStats] = []
    for item in totals:
        pct = percentiles_map.get(item.provider)
        results.append(
            ProviderStats(
                provider=item.provider,
                requests=item.total_requests,
                error_count=item.error_count,
                error_rate=item.error_rate,
                p50_ms=pct.p50_ms if pct else 0.0,
                p95_ms=pct.p95_ms if pct else 0.0,
                p99_ms=pct.p99_ms if pct else 0.0,
                cost_usd=item.total_cost_usd,
            )
        )
    return results


def get_key_stats(
    db: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
) -> list[KeyStats]:
    """Return per-API-key request count, throttled count, and cost."""
    scoped_tenant = tenant_id.strip() if tenant_id and tenant_id.strip() else None

    key_query = db.query(ApiKey).order_by(ApiKey.id.asc())
    if scoped_tenant is not None:
        key_query = key_query.filter(
            or_(
                ApiKey.tenant_id == scoped_tenant,
                (ApiKey.tenant_id.is_(None)) & (ApiKey.name == scoped_tenant),
            )
        )
    keys = key_query.all()

    log_query = db.query(
        RequestLog.api_key_id.label("api_key_id"),
        func.count(RequestLog.id).label("requests"),
        func.coalesce(func.sum(RequestLog.cost_usd), 0.0).label("cost_usd"),
    ).filter(RequestLog.api_key_id.isnot(None))
    log_query = _apply_filters(
        log_query,
        start_time=start_time,
        end_time=end_time,
        tenant_id=scoped_tenant,
    )
    usage_by_key = {
        int(row.api_key_id): (int(row.requests or 0), round(float(row.cost_usd or 0.0), 10))
        for row in log_query.group_by(RequestLog.api_key_id).all()
    }

    return [
        KeyStats(
            key_id=key.id,
            name=key.name,
            tenant_id=key.tenant_id,
            active=key.active,
            rate_limit=key.rate_limit,
            requests=usage_by_key.get(key.id, (0, 0.0))[0],
            throttled_count=int(key.throttled_count or 0),
            cost_usd=usage_by_key.get(key.id, (0, 0.0))[1],
        )
        for key in keys
    ]


def _truncate_bucket(dt: datetime, bucket: TimeBucket) -> datetime:
    utc_dt = _normalize_utc(dt)
    if utc_dt is not None and utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    if utc_dt is None:
        raise ValueError("created_at cannot be None")
    if bucket == "minute":
        return utc_dt.replace(second=0, microsecond=0)
    return utc_dt.replace(minute=0, second=0, microsecond=0)


def get_request_timeseries(
    db: Session,
    bucket: TimeBucket = "hour",
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
) -> list[TimeSeriesPoint]:
    """Bucket matching RequestLog rows by minute or hour in chronological order."""
    if bucket not in ("minute", "hour"):
        raise ValueError("bucket must be 'minute' or 'hour'.")

    query = db.query(
        RequestLog.created_at,
        RequestLog.status,
        RequestLog.cost_usd,
        RequestLog.cache_hit,
    )
    query = _apply_filters(query, start_time=start_time, end_time=end_time, tenant_id=tenant_id)
    rows = query.order_by(RequestLog.created_at.asc()).all()
    if not rows:
        return []

    buckets: dict[datetime, dict[str, float | int]] = {}
    for created_at, status, cost_usd, cache_hit in rows:
        bucket_dt = _truncate_bucket(created_at, bucket)
        entry = buckets.get(bucket_dt)
        if entry is None:
            entry = {"requests": 0, "error_count": 0, "cache_hits": 0, "cost_usd": 0.0}
            buckets[bucket_dt] = entry
        entry["requests"] = int(entry["requests"]) + 1
        if status != "success":
            entry["error_count"] = int(entry["error_count"]) + 1
        if cache_hit:
            entry["cache_hits"] = int(entry["cache_hits"]) + 1
        entry["cost_usd"] = float(entry["cost_usd"]) + float(cost_usd or 0.0)

    return [
        TimeSeriesPoint(
            bucket_start=bucket_dt,
            requests=int(vals["requests"]),
            error_count=int(vals["error_count"]),
            cache_hits=int(vals["cache_hits"]),
            cost_usd=round(float(vals["cost_usd"]), 10),
        )
        for bucket_dt, vals in sorted(buckets.items(), key=lambda pair: pair[0])
    ]


class FallbackEvent(BaseModel):
    """Single cross-provider fallback transition extracted from RequestLog.attempts (Day 49)."""

    request_id: str | None = None
    timestamp: datetime
    from_provider: str
    to_provider: str
    destination_status: int | str | None = None
    error_category: str | None = None
    error_reason: str | None = None


def get_recent_fallback_events(
    db: Session,
    limit: int = 20,
    tenant_id: str | None = None,
) -> list[FallbackEvent]:
    """
    Extract the most recent cross-provider fallback events from RequestLog.attempts.

    Retries against the same provider (A -> A) are excluded; only actual provider
    transitions (A -> B) are emitted. Error reasons are sanitized on read for
    defense in depth against any legacy unsanitized rows.
    """
    if limit <= 0:
        return []

    query = db.query(RequestLog).filter(RequestLog.attempts.isnot(None))
    if tenant_id is not None and tenant_id.strip():
        query = query.filter(RequestLog.tenant_id == tenant_id.strip())

    rows = query.order_by(RequestLog.created_at.desc(), RequestLog.id.desc()).yield_per(100)

    events: list[FallbackEvent] = []
    for row in rows:
        attempts = row.attempts or []
        if len(attempts) < 2:
            continue

        # Walk transitions in reverse so the latest fallback in a request appears first
        for idx in range(len(attempts) - 1, 0, -1):
            prev_att = attempts[idx - 1]
            curr_att = attempts[idx]
            if not isinstance(prev_att, dict) or not isinstance(curr_att, dict):
                continue

            from_prov = str(prev_att.get("provider") or "").strip()
            to_prov = str(curr_att.get("provider") or "").strip()
            if not from_prov or not to_prov:
                continue
            # Distinguish retries (same provider) from actual fallbacks (different provider)
            if from_prov.lower() == to_prov.lower():
                continue

            raw_reason = prev_att.get("error") or prev_att.get("error_category") or "Provider failed"
            events.append(
                FallbackEvent(
                    request_id=row.request_id,
                    timestamp=row.created_at,
                    from_provider=from_prov,
                    to_provider=to_prov,
                    destination_status=curr_att.get("status"),
                    error_category=prev_att.get("error_category"),
                    error_reason=sanitize_error_message(str(raw_reason)),
                )
            )
            if len(events) >= limit:
                return events

    return events
