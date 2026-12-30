from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_MESSAGE_CHARS = 32_000
MAX_MESSAGES = 100
MAX_TOTAL_CONTENT_CHARS = 100_000


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class ChatRequest(BaseModel):
    messages: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    model: str | None = None
    max_tokens: int = Field(default=256, ge=1, le=4096)
    temperature: float = Field(default=1.0, ge=0, le=2)
    force_cache: bool = False

    @model_validator(mode="after")
    def validate_total_payload_size(self) -> "ChatRequest":
        total_chars = sum(len(m.content) for m in self.messages)
        if total_chars > MAX_TOTAL_CONTENT_CHARS:
            raise ValueError(
                f"Total message content length ({total_chars}) exceeds maximum of {MAX_TOTAL_CONTENT_CHARS} characters."
            )
        return self


FinishReason = Literal["stop", "length", "content_filter"]


class ChatResponse(BaseModel):
    # Internal provider metadata survives cache hits without changing the native response or pricing key.
    reported_model: str | None = Field(default=None, exclude=True)
    finish_reason: FinishReason | None = Field(default=None, exclude=True)
    text: str
    provider: str
    model: str
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    latency_ms: float = Field(ge=0)
    cache_hit: bool = False


class AttemptLog(BaseModel):
    attempt: int
    provider: str
    status: int | str
    duration_ms: float | int
    error: str | None = None
    error_category: str | None = None


class RequestLogResponse(BaseModel):
    id: int
    request_id: str | None = None
    tenant_id: str | None = None
    created_at: datetime
    provider: str
    model: str
    status: str
    latency_ms: int
    tokens_in: int
    tokens_out: int
    routing_decision: str | None = None
    attempts: list[dict[str, Any]] | None = None
    cache_hit: bool = False
    cost_usd: float = 0.0
    usage_source: str = "estimated"

    model_config = {"from_attributes": True}


# ============================================================================
# Admin API Schemas (Day 32)
# ============================================================================


class CreateApiKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    rate_limit: int = Field(default=60, ge=1)
    tenant_id: str | None = Field(default=None, max_length=50)


class CreateApiKeyResponse(BaseModel):
    id: int
    name: str
    tenant_id: str
    rate_limit: int
    key: str  # Plaintext key returned ONCE
    active: bool
    created_at: datetime


class RevokeApiKeyRequest(BaseModel):
    key: str | None = None
    key_id: int | None = None


class RevokeApiKeyResponse(BaseModel):
    status: str
    message: str
    key_id: int | None = None


# ============================================================================
# Stats Summary Schemas (Day 45)
# ============================================================================


class StatsTimeRangeParams(BaseModel):
    """Pydantic-validated `from` and `to` query parameters for stats endpoints."""

    start_time: datetime | None = Field(default=None, alias="from")
    end_time: datetime | None = Field(default=None, alias="to")

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def validate_time_window(self) -> "StatsTimeRangeParams":
        start = self.start_time.astimezone(UTC) if self.start_time and self.start_time.tzinfo else self.start_time
        end = self.end_time.astimezone(UTC) if self.end_time and self.end_time.tzinfo else self.end_time
        if start is not None and end is not None and start > end:
            raise ValueError("'from' must be less than or equal to 'to'.")
        self.start_time = start
        self.end_time = end
        return self


class StatsSummaryResponse(BaseModel):
    """Top-level dashboard metrics returned by GET /v1/stats/summary."""

    total_requests: int
    error_count: int
    error_rate: float
    cache_hits: int
    cache_hit_rate: float
    total_cost_usd: float
    window_start: datetime | None = None
    window_end: datetime | None = None


# ============================================================================
# Provider, Key & Timeseries Stats Schemas (Day 46)
# ============================================================================


class ProviderStatsResponse(BaseModel):
    """Per-provider breakdown returned by GET /v1/stats/providers."""

    provider: str
    requests: int
    error_count: int
    error_rate: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    cost_usd: float


class KeyStatsResponse(BaseModel):
    """Per-API-key usage breakdown returned by GET /v1/stats/keys."""

    key_id: int
    name: str
    tenant_id: str | None = None
    active: bool
    rate_limit: int
    requests: int
    throttled_count: int
    cost_usd: float


class TimeSeriesPointResponse(BaseModel):
    """Single time-bucketed point returned by GET /v1/stats/timeseries."""

    bucket_start: datetime
    requests: int
    error_count: int
    cache_hits: int
    cost_usd: float


# ============================================================================
# Circuit Breaker & Fallback Event Schemas (Day 49)
# ============================================================================


class BreakerStateResponse(BaseModel):
    """Read-only state snapshot for an individual provider circuit breaker."""

    provider: str
    state: Literal["closed", "open", "half_open"]
    failure_count: int
    failure_threshold: int
    recovery_timeout: float
    probe_in_flight: bool = False
    cooldown_remaining_seconds: float = 0.0


class FallbackEventResponse(BaseModel):
    """Sanitized cross-provider fallback event extracted from attempt logs."""

    request_id: str | None = None
    timestamp: datetime
    from_provider: str
    to_provider: str
    destination_status: int | str | None = None
    error_category: str | None = None
    error_reason: str | None = None


class BreakersStatsResponse(BaseModel):
    """Response payload for GET /v1/stats/breakers."""

    breakers: list[BreakerStateResponse]
    fallback_events: list[FallbackEventResponse]
    scope: str = "per_worker_in_memory"
    note: str = (
        "Circuit breaker states are stored in memory per worker process and are not shared across multiple replicas."
    )
