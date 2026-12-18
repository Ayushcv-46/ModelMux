"""
Database Aggregate Queries for Request Totals & Error Rates (Day 43).

Computes total requests, estimated total cost, and error rate across all requests
or grouped by provider, with optional UTC time-range and tenant filtering.
"""

from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy import case, func
from sqlalchemy.orm import Query, Session

from app.db import RequestLog


class RequestTotals(BaseModel):
    """Aggregate totals across matching RequestLog rows."""

    total_requests: int
    error_count: int
    error_rate: float
    total_cost_usd: float


class ProviderTotals(BaseModel):
    """Aggregate totals grouped by provider."""

    provider: str
    total_requests: int
    error_count: int
    error_rate: float
    total_cost_usd: float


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


def get_request_totals(
    db: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    tenant_id: str | None = None,
) -> RequestTotals:
    """Return total requests, error count/rate, and total estimated cost in USD."""
    query = db.query(
        func.count(RequestLog.id).label("total_requests"),
        _error_count_expr().label("error_count"),
        func.coalesce(func.sum(RequestLog.cost_usd), 0.0).label("total_cost_usd"),
    )
    query = _apply_filters(query, start_time=start_time, end_time=end_time, tenant_id=tenant_id)
    row = query.one()

    total_requests = int(row.total_requests or 0)
    error_count = int(row.error_count or 0)
    error_rate = (error_count / total_requests) if total_requests > 0 else 0.0
    total_cost_usd = round(float(row.total_cost_usd or 0.0), 10)

    return RequestTotals(
        total_requests=total_requests,
        error_count=error_count,
        error_rate=error_rate,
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
