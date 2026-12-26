"""Metrics, pricing, and statistics utilities for ModelMux."""

from app.stats.pricing import CostEstimate, estimate_cost, estimate_cost_detail
from app.stats.queries import (
    FallbackEvent,
    KeyStats,
    ProviderLatencyPercentiles,
    ProviderStats,
    ProviderTotals,
    RequestTotals,
    TimeBucket,
    TimeSeriesPoint,
    compute_latency_percentiles,
    get_key_stats,
    get_provider_latency_percentiles,
    get_provider_stats,
    get_recent_fallback_events,
    get_request_timeseries,
    get_request_totals,
    get_totals_by_provider,
)

__all__ = [
    "CostEstimate",
    "FallbackEvent",
    "KeyStats",
    "ProviderLatencyPercentiles",
    "ProviderStats",
    "ProviderTotals",
    "RequestTotals",
    "TimeBucket",
    "TimeSeriesPoint",
    "compute_latency_percentiles",
    "estimate_cost",
    "estimate_cost_detail",
    "get_key_stats",
    "get_provider_latency_percentiles",
    "get_provider_stats",
    "get_recent_fallback_events",
    "get_request_timeseries",
    "get_request_totals",
    "get_totals_by_provider",
]
