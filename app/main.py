import json
import logging
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated

import httpx
import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.auth import (
    StatsAuthContext,
    create_api_key,
    get_current_api_key,
    get_optional_api_key,
    get_stats_auth_context,
    hash_api_key,
    verify_admin_secret,
)
from app.cache import CacheUnavailableError, ResponseCache, build_cache_key
from app.config import load_yaml_config, settings
from app.db import ApiKey, RequestLog, get_db, init_db
from app.errors import ProviderError
from app.openai_compat import ChatCompletion, CompletionError, CompletionRequest, CompletionRoute
from app.providers.base import BaseProvider
from app.providers.gemini import GeminiProvider
from app.providers.groq import GroqProvider
from app.providers.mock import MockProvider
from app.providers.ollama import OllamaProvider
from app.ratelimit import InMemoryRateLimiter, RateLimiter
from app.reliability import execute_fallback_chain
from app.reliability.circuit_breaker import get_breaker_snapshots
from app.reliability.sanitizer import redact_url_password, sanitize_error_message
from app.routing.router import Router
from app.routing.strategy import (
    ExplicitStrategy,
    PriorityStrategy,
    RoundRobinStrategy,
)
from app.schemas import (
    BreakersStatsResponse,
    BreakerStateResponse,
    ChatRequest,
    ChatResponse,
    CreateApiKeyRequest,
    CreateApiKeyResponse,
    FallbackEventResponse,
    KeyStatsResponse,
    ProviderStatsResponse,
    RequestLogResponse,
    RevokeApiKeyRequest,
    RevokeApiKeyResponse,
    StatsSummaryResponse,
    StatsTimeRangeParams,
    TimeSeriesPointResponse,
)
from app.stats import (
    TimeBucket,
    estimate_cost,
    get_key_stats,
    get_provider_stats,
    get_recent_fallback_events,
    get_request_timeseries,
    get_request_totals,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: ensure tables exist in the database
    init_db()

    # Configure connection pool limits and timeouts for upstream providers
    limits = httpx.Limits(
        max_keepalive_connections=20,  # keep up to 20 idle warm sockets
        max_connections=100,  # allow up to 100 concurrent requests
    )
    timeout = httpx.Timeout(
        timeout=60.0,  # overall operation deadline
        connect=5.0,  # max 5s to establish TCP/TLS connection
    )
    app.state.http_client = httpx.AsyncClient(limits=limits, timeout=timeout)

    # Initialize Async Redis connection (Day 33)
    cfg = load_yaml_config()
    redis_url = getattr(settings, "redis_url", None) or cfg.redis.url
    safe_redis_url = redact_url_password(redis_url)
    try:
        redis_client = aioredis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=cfg.redis.connect_timeout,
        )
        await redis_client.ping()
        app.state.redis = redis_client
        logger.info(f"Connected to Redis at {safe_redis_url}")
    except Exception as exc:
        app.state.redis = None
        logger.warning(
            f"Could not connect to Redis at {safe_redis_url}: {exc}. Running in degraded mode without Redis."
        )

    yield

    # Shutdown: gracefully close Redis and HTTP client
    if hasattr(app.state, "redis") and app.state.redis is not None:
        try:
            await app.state.redis.aclose()
        except Exception:
            pass

    if hasattr(app.state, "http_client") and app.state.http_client is not None:
        await app.state.http_client.aclose()


app = FastAPI(title="ModelMux", lifespan=lifespan)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Dependency: returns the shared AsyncClient from app.state
# ---------------------------------------------------------------------------
def get_http_client(request: Request) -> httpx.AsyncClient | None:
    """Return the shared connection-pooled AsyncClient from app.state."""
    return getattr(request.app.state, "http_client", None)


def get_redis(request: Request) -> aioredis.Redis | None:
    """Return the shared Async Redis client from app.state, or None if unavailable."""
    return getattr(request.app.state, "redis", None)


def get_response_cache(request: Request) -> ResponseCache:
    """Return a ResponseCache configured with YAML TTL, enabled flag, and failure policy."""
    redis_client = getattr(request.app.state, "redis", None)
    cfg = load_yaml_config()
    return ResponseCache(
        redis_client=redis_client,
        ttl_seconds=cfg.cache.ttl_seconds,
        enabled=cfg.cache.enabled,
        failure_policy=cfg.cache.failure_policy,
    )


def get_rate_limiter(request: Request) -> RateLimiter | InMemoryRateLimiter | None:
    """
    Return a RateLimiter backed by Redis when connected.

    When Redis is unavailable:
    - fail_open (default): fall back to InMemoryRateLimiter so requests continue.
    - fail_closed: return None so callers reject with HTTP 503.
    """
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        limiter = getattr(request.app.state, "redis_rate_limiter", None)
        if limiter is None or limiter.redis is not redis_client:
            limiter = RateLimiter(redis_client=redis_client)
            request.app.state.redis_rate_limiter = limiter
        return limiter

    cfg = load_yaml_config()
    if cfg.rate_limit.failure_policy == "fail_closed":
        return None

    in_mem = getattr(request.app.state, "in_memory_limiter", None)
    if in_mem is None:
        in_mem = InMemoryRateLimiter()
        request.app.state.in_memory_limiter = in_mem
    return in_mem


# ---------------------------------------------------------------------------
# Dependency: creates the router configured with the active strategy
# ---------------------------------------------------------------------------
def get_router(
    client: httpx.AsyncClient | None = Depends(get_http_client),
) -> Router:
    """
    Instantiate providers and return Router configured with the strategy
    specified in config.yaml (PriorityStrategy, RoundRobinStrategy, or ExplicitStrategy).
    """
    mock_failure_rate = float(os.getenv("MOCK_FAILURE_RATE", "0.0"))
    providers: dict[str, BaseProvider] = {
        "groq": GroqProvider(client=client),
        "gemini": GeminiProvider(client=client),
        "ollama": OllamaProvider(client=client),
        "mock": MockProvider(failure_rate=mock_failure_rate),
    }

    cfg = load_yaml_config()
    strategy_name = cfg.routing.strategy.lower()

    if strategy_name == "round_robin":
        strategy = RoundRobinStrategy(provider_order=cfg.routing.priority)
    elif strategy_name == "explicit":
        fallback_strategy = PriorityStrategy(priority=cfg.routing.priority)
        strategy = ExplicitStrategy(
            model_to_provider=cfg.model_to_provider,
            default_strategy=fallback_strategy,
        )
    else:
        # Default: PriorityStrategy
        strategy = PriorityStrategy(priority=cfg.routing.priority)

    return Router(providers=providers, strategy=strategy)


# ---------------------------------------------------------------------------
# Dependency: returns the primary active provider from the Router.
# Tests can swap this via app.dependency_overrides[get_provider] = ...
# ---------------------------------------------------------------------------
def get_provider(
    request: ChatRequest | None = None,
    client: httpx.AsyncClient | None = Depends(get_http_client),
    router: Router | None = Depends(get_router),
) -> BaseProvider:
    """Return the top-priority provider determined by the router and request."""
    if not isinstance(router, Router):
        router = get_router(client=client)
    return router.get_primary_provider(request=request)


# ---------------------------------------------------------------------------
# Exception handler: turns any ProviderError into a structured JSON response.
# ---------------------------------------------------------------------------
@app.exception_handler(ProviderError)
async def provider_error_handler(request: Request, exc: ProviderError):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "type": type(exc).__name__,
                "message": sanitize_error_message(exc.message),
                "provider": exc.provider,
            }
        },
    )


@app.get("/dashboard", include_in_schema=False)
async def dashboard() -> FileResponse:
    """Serve the ModelMux observability dashboard HTML (Day 47)."""
    return FileResponse(STATIC_DIR / "dashboard.html")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/health")
async def health(request: Request) -> dict[str, str]:
    """Health check endpoint reporting application and Redis connection status."""
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        try:
            pong = await redis_client.ping()
            if pong:
                return {"status": "ok", "redis": "up"}
        except Exception:
            return {"status": "degraded", "redis": "down"}
    return {"status": "degraded", "redis": "down"}


# ---------------------------------------------------------------------------
# Admin Routes (Day 32)
# ---------------------------------------------------------------------------
@app.post("/admin/keys", response_model=CreateApiKeyResponse)
def admin_create_key(
    body: CreateApiKeyRequest,
    admin: str = Depends(verify_admin_secret),
    db: Session = Depends(get_db),
) -> CreateApiKeyResponse:
    """Create a new client API key. Protected by ADMIN_SECRET."""
    record, plain_key = create_api_key(
        db=db,
        name=body.name,
        rate_limit=body.rate_limit,
        tenant_id=body.tenant_id,
    )
    return CreateApiKeyResponse(
        id=record.id,
        name=record.name,
        tenant_id=record.tenant_id or record.name,
        rate_limit=record.rate_limit,
        key=plain_key,  # Returned ONCE
        active=record.active,
        created_at=record.created_at,
    )


@app.post("/admin/keys/revoke", response_model=RevokeApiKeyResponse)
def admin_revoke_key(
    body: RevokeApiKeyRequest,
    admin: str = Depends(verify_admin_secret),
    db: Session = Depends(get_db),
) -> RevokeApiKeyResponse:
    """Revoke an active API key by key_id or key string. Protected by ADMIN_SECRET."""
    query = db.query(ApiKey)
    if body.key_id is not None:
        record = query.filter(ApiKey.id == body.key_id).first()
    elif body.key is not None and body.key.strip():
        kh = hash_api_key(body.key)
        record = query.filter(ApiKey.key_hash == kh).first()
    else:
        raise HTTPException(status_code=400, detail="Must provide either 'key_id' or 'key' to revoke.")

    if record is None:
        raise HTTPException(status_code=404, detail="API key not found.")

    record.active = False
    db.commit()

    return RevokeApiKeyResponse(
        status="revoked",
        message=f"API key '{record.name}' (id={record.id}) has been revoked.",
        key_id=record.id,
    )


# ---------------------------------------------------------------------------
# Core Chat Route (Day 8 / 32)
# ---------------------------------------------------------------------------
@app.post("/v1/chat", response_model=ChatResponse)
@app.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    response_obj: Response,
    req: Request = None,
    api_key: ApiKey = Depends(get_current_api_key),
    limiter: RateLimiter | InMemoryRateLimiter | None = Depends(get_rate_limiter),
    cache: ResponseCache | None = Depends(get_response_cache),
    provider: BaseProvider = Depends(get_provider),
    router: Router = Depends(get_router),
    db: Session = Depends(get_db),
) -> ChatResponse:
    return await process_chat(request, response_obj, req, api_key, limiter, cache, provider, router, db)


completion_router = APIRouter(
    route_class=CompletionRoute,
    responses={code: {"model": CompletionError} for code in (400, 401, 403, 422, 429, 500, 502, 503, 504)},
)


@completion_router.post("/v1/chat/completions", response_model=ChatCompletion)
async def chat_completions(
    request: CompletionRequest,
    response_obj: Response,
    req: Request,
    api_key: ApiKey = Depends(get_current_api_key),
    limiter: RateLimiter | InMemoryRateLimiter | None = Depends(get_rate_limiter),
    cache: ResponseCache | None = Depends(get_response_cache),
    router: Router = Depends(get_router),
    db: Session = Depends(get_db),
) -> ChatCompletion:
    result = await process_chat(request.to_chat_request(), response_obj, req, api_key, limiter, cache, None, router, db)
    return ChatCompletion.from_chat(result)


app.include_router(completion_router)


async def process_chat(
    request: ChatRequest,
    response_obj: Response,
    req: Request | None,
    api_key: ApiKey,
    limiter: RateLimiter | InMemoryRateLimiter | None,
    cache: ResponseCache | None,
    provider: BaseProvider | None,
    router: Router,
    db: Session,
) -> ChatResponse:
    """
    Accept a ChatRequest, enforce per-key rate limiting, check exact-match response
    cache before routing, forward cache misses to the active provider selected by the
    router, log the outcome (success or failure) to the database, and return ChatResponse.
    Protected by API Key authentication and configurable Redis failure policies.
    """
    cfg = load_yaml_config()

    # Snapshot API key metadata and release the auth DB connection BEFORE awaiting
    # Redis or upstream LLM providers (Day 56: prevents QueuePool exhaustion/deadlock).
    is_api_key_record = isinstance(api_key, ApiKey)
    api_key_id = api_key.id if is_api_key_record else None
    tenant_id = (api_key.tenant_id or api_key.name) if is_api_key_record else "default"
    limit_per_min = float(max(1, api_key.rate_limit)) if is_api_key_record else None
    if db is not None and hasattr(db, "close"):
        db.close()

    # Per-key rate limit check (runs immediately after Auth)
    if is_api_key_record and limit_per_min is not None:
        if limiter is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Rate limiting service unavailable.",
            )
        try:
            allowed, retry_after = await limiter.check(
                key_id=api_key_id,
                capacity=limit_per_min,
                refill_rate=limit_per_min / 60.0,
            )
        except Exception as exc:
            logger.warning(
                "Rate limiter check failed (%s): %s",
                cfg.rate_limit.failure_policy,
                exc,
            )
            if cfg.rate_limit.failure_policy == "fail_closed":
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Rate limiting service unavailable.",
                ) from exc
        else:
            if not allowed:
                db.query(ApiKey).filter(ApiKey.id == api_key_id).update(
                    {ApiKey.throttled_count: ApiKey.throttled_count + 1}
                )
                db.commit()
                retry_seconds = str(max(1, math.ceil(retry_after)))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Too many requests.",
                    headers={
                        "Retry-After": retry_seconds,
                        "X-RateLimit-Remaining": "0",
                    },
                )
            response_obj.headers["X-RateLimit-Remaining"] = str(limiter.last_remaining)

    start_time = time.perf_counter()
    model_name = request.model or getattr(provider, "name", "unknown")
    request_id = (
        req.headers.get("x-request-id")
        if req and hasattr(req, "headers") and req.headers.get("x-request-id")
        else f"req_{uuid.uuid4().hex[:12]}"
    )

    # Step 1: Check Redis cache before routing (only when safe: temp <= 0 or force_cache)
    cacheable = cache is not None and ResponseCache.is_cacheable(request, enabled=cache.enabled)
    cache_key = build_cache_key(request, tenant_id=tenant_id, model=request.model) if cacheable else None
    if cache is not None and cache_key is not None:
        try:
            cached_response = await cache.get(cache_key)
        except CacheUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Response cache unavailable.",
            ) from exc
        if cached_response is not None:
            elapsed_ms = round((time.perf_counter() - start_time) * 1000, 3)
            cached_response.latency_ms = elapsed_ms
            cached_response.cache_hit = True

            log_entry = RequestLog(
                request_id=request_id,
                tenant_id=tenant_id,
                api_key_id=api_key_id,
                provider=cached_response.provider,
                model=cached_response.model,
                status="success",
                latency_ms=int(elapsed_ms),
                tokens_in=cached_response.tokens_in,
                tokens_out=cached_response.tokens_out,
                routing_decision="cache",
                attempts=[],
                cache_hit=True,
                cost_usd=0.0,
                usage_source="cache",
            )
            db.add(log_entry)
            db.commit()

            return cached_response

    routing_decision = (
        getattr(router.strategy, "name", router.strategy.__class__.__name__)
        if router and hasattr(router, "strategy")
        else "Direct"
    )

    if provider is not None and get_provider in app.dependency_overrides:
        candidate_providers = [provider]
    elif router:
        candidate_providers = router.get_providers(request=request)
    else:
        candidate_providers = [provider]

    attempts_log: list[dict] = []
    try:
        response = await execute_fallback_chain(
            providers=candidate_providers,
            request=request,
            cfg=cfg,
            attempts_log=attempts_log,
        )
        response.cache_hit = False
        latency_ms = int((time.perf_counter() - start_time) * 1000)

        # Store successful response in cache with TTL from config
        if cache is not None and cache_key is not None:
            try:
                await cache.set(cache_key, response, ttl_seconds=cfg.cache.ttl_seconds)
            except CacheUnavailableError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Response cache unavailable.",
                ) from exc

        cost_usd = estimate_cost(
            model=response.model,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            prices=cfg.prices,
        )
        usage_source = (
            "measured"
            if response.provider != "mock" and (response.tokens_in > 0 or response.tokens_out > 0)
            else "estimated"
        )

        # Log successful completion
        log_entry = RequestLog(
            request_id=request_id,
            tenant_id=tenant_id,
            api_key_id=api_key_id,
            provider=response.provider,
            model=response.model,
            status="success",
            latency_ms=latency_ms,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            routing_decision=routing_decision,
            attempts=attempts_log,
            cache_hit=False,
            cost_usd=cost_usd,
            usage_source=usage_source,
        )
        db.add(log_entry)
        db.commit()

        return response

    except ProviderError as exc:
        latency_ms = int((time.perf_counter() - start_time) * 1000)

        # Estimate input tokens from prompt even on failure
        tokens_in = sum(len(m.content.split()) for m in request.messages)

        # Log failure with error type (ensure provider is never None); never cache failures
        log_entry = RequestLog(
            request_id=request_id,
            tenant_id=tenant_id,
            api_key_id=api_key_id,
            provider=exc.provider or getattr(provider, "name", "unknown"),
            model=model_name,
            status=type(exc).__name__,
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=0,
            routing_decision=routing_decision,
            attempts=attempts_log,
            cache_hit=False,
            cost_usd=0.0,
            usage_source="estimated",
        )
        db.add(log_entry)
        db.commit()

        # Re-raise so provider_error_handler returns the proper HTTP error response
        raise exc


@app.get("/v1/requests", response_model=list[RequestLogResponse])
@app.get("/requests", response_model=list[RequestLogResponse])
def get_requests(
    provider: Annotated[str | None, Query(description="Filter by provider name (e.g. 'groq')")] = None,
    status: Annotated[str | None, Query(description="Filter by status (e.g. 'success', 'ProviderTimeout')")] = None,
    tenant_id: Annotated[str | None, Query(description="Filter by tenant ID (admin only)")] = None,
    request_id: Annotated[str | None, Query(description="Filter by request ID substring")] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="Max logs to return (1-100)")] = 50,
    offset: Annotated[int, Query(ge=0, description="Number of logs to skip")] = 0,
    db: Session = Depends(get_db),
    api_key: ApiKey | None = Depends(get_optional_api_key),
) -> list[RequestLog]:
    """
    Retrieve request history with filtering by provider/status/tenant/request_id and pagination (limit/offset).
    Tenant Scoping: Non-admin tenant keys are strictly scoped to their own tenant_id.
    """
    query = db.query(RequestLog)

    # Tenant scoping (Engineering refinement)
    if isinstance(api_key, ApiKey):
        scoped_tenant = api_key.tenant_id or api_key.name
        query = query.filter(RequestLog.tenant_id == scoped_tenant)
    elif tenant_id is not None and isinstance(tenant_id, str) and tenant_id.strip():
        query = query.filter(RequestLog.tenant_id == tenant_id.strip())

    if provider is not None and isinstance(provider, str) and provider.strip():
        query = query.filter(RequestLog.provider.ilike(provider.strip()))
    if status is not None and isinstance(status, str) and status.strip():
        query = query.filter(RequestLog.status.ilike(status.strip()))
    if request_id is not None and isinstance(request_id, str) and request_id.strip():
        query = query.filter(RequestLog.request_id.ilike(f"%{request_id.strip()}%"))

    return query.order_by(RequestLog.id.desc()).offset(offset).limit(limit).all()


def get_stats_time_range(
    from_: Annotated[
        datetime | None,
        Query(alias="from", description="Start of UTC time window (ISO 8601)"),
    ] = None,
    to: Annotated[
        datetime | None,
        Query(alias="to", description="End of UTC time window (ISO 8601)"),
    ] = None,
) -> StatsTimeRangeParams:
    """Validate `from` and `to` query parameters using Pydantic."""
    try:
        return StatsTimeRangeParams(start_time=from_, end_time=to)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=json.loads(exc.json()),
        ) from exc


@app.get("/v1/stats/summary", response_model=StatsSummaryResponse)
def get_stats_summary(
    time_range: StatsTimeRangeParams = Depends(get_stats_time_range),
    tenant_id: Annotated[
        str | None,
        Query(description="Filter by tenant ID (unauthenticated/admin)"),
    ] = None,
    db: Session = Depends(get_db),
    api_key: ApiKey | None = Depends(get_optional_api_key),
) -> StatsSummaryResponse:
    """
    Read-only dashboard summary endpoint (Day 45).
    Returns total requests, error count/rate, cache hits/rate, and total cost.
    Non-admin API keys are strictly scoped to their own tenant_id.
    """
    effective_tenant: str | None = None
    if isinstance(api_key, ApiKey):
        effective_tenant = api_key.tenant_id or api_key.name
    elif tenant_id is not None and isinstance(tenant_id, str) and tenant_id.strip():
        effective_tenant = tenant_id.strip()

    totals = get_request_totals(
        db=db,
        start_time=time_range.start_time,
        end_time=time_range.end_time,
        tenant_id=effective_tenant,
    )
    return StatsSummaryResponse(
        total_requests=totals.total_requests,
        error_count=totals.error_count,
        error_rate=totals.error_rate,
        cache_hits=totals.cache_hits,
        cache_hit_rate=totals.cache_hit_rate,
        total_cost_usd=totals.total_cost_usd,
        window_start=time_range.start_time,
        window_end=time_range.end_time,
    )


def _resolve_stats_tenant(auth_ctx: StatsAuthContext, requested_tenant_id: str | None) -> str | None:
    """Enforce admin-only global access and reject cross-tenant queries from non-admin keys."""
    cleaned = (
        requested_tenant_id.strip() if isinstance(requested_tenant_id, str) and requested_tenant_id.strip() else None
    )
    if auth_ctx.is_admin:
        return cleaned
    if cleaned is not None and cleaned != auth_ctx.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Non-admin keys cannot access other tenants' statistics.",
        )
    return auth_ctx.tenant_id


@app.get("/v1/stats/providers", response_model=list[ProviderStatsResponse])
def get_stats_providers(
    time_range: StatsTimeRangeParams = Depends(get_stats_time_range),
    tenant_id: Annotated[
        str | None,
        Query(description="Filter by tenant ID (admin only for other tenants)"),
    ] = None,
    db: Session = Depends(get_db),
    auth_ctx: StatsAuthContext = Depends(get_stats_auth_context),
) -> list[ProviderStatsResponse]:
    """
    Per-provider statistics endpoint (Day 46): requests, error rate, p50/p95/p99 latency, and cost.
    Requires API key (scoped to tenant) or X-Admin-Secret (global/filterable).
    """
    effective_tenant = _resolve_stats_tenant(auth_ctx, tenant_id)
    rows = get_provider_stats(
        db=db,
        start_time=time_range.start_time,
        end_time=time_range.end_time,
        tenant_id=effective_tenant,
    )
    return [ProviderStatsResponse(**item.model_dump()) for item in rows]


@app.get("/v1/stats/keys", response_model=list[KeyStatsResponse])
def get_stats_keys(
    time_range: StatsTimeRangeParams = Depends(get_stats_time_range),
    tenant_id: Annotated[
        str | None,
        Query(description="Filter by tenant ID (admin only for other tenants)"),
    ] = None,
    db: Session = Depends(get_db),
    auth_ctx: StatsAuthContext = Depends(get_stats_auth_context),
) -> list[KeyStatsResponse]:
    """
    Per-API-key statistics endpoint (Day 46): requests, throttled count, and cost.
    Scoped to the requesting owner/tenant; global view requires X-Admin-Secret.
    """
    effective_tenant = _resolve_stats_tenant(auth_ctx, tenant_id)
    rows = get_key_stats(
        db=db,
        start_time=time_range.start_time,
        end_time=time_range.end_time,
        tenant_id=effective_tenant,
    )
    return [KeyStatsResponse(**item.model_dump()) for item in rows]


@app.get("/v1/stats/timeseries", response_model=list[TimeSeriesPointResponse])
def get_stats_timeseries(
    bucket: Annotated[
        TimeBucket,
        Query(description="Time bucket granularity: 'minute' or 'hour'"),
    ] = "hour",
    time_range: StatsTimeRangeParams = Depends(get_stats_time_range),
    tenant_id: Annotated[
        str | None,
        Query(description="Filter by tenant ID (admin only for other tenants)"),
    ] = None,
    db: Session = Depends(get_db),
    auth_ctx: StatsAuthContext = Depends(get_stats_auth_context),
) -> list[TimeSeriesPointResponse]:
    """
    Time-bucketed request volume, errors, cache hits, and cost (Day 46).
    Buckets requests by 'minute' or 'hour' with tenant isolation and admin global access.
    """
    effective_tenant = _resolve_stats_tenant(auth_ctx, tenant_id)
    rows = get_request_timeseries(
        db=db,
        bucket=bucket,
        start_time=time_range.start_time,
        end_time=time_range.end_time,
        tenant_id=effective_tenant,
    )
    return [TimeSeriesPointResponse(**item.model_dump()) for item in rows]


@app.get("/v1/stats/breakers", response_model=BreakersStatsResponse)
def get_stats_breakers(
    tenant_id: Annotated[
        str | None,
        Query(description="Filter fallback events by tenant ID (admin only for other tenants)"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=20, description="Max recent fallback events (1-20)")] = 20,
    db: Session = Depends(get_db),
    auth_ctx: StatsAuthContext = Depends(get_stats_auth_context),
) -> BreakersStatsResponse:
    """
    Read-only circuit breaker state and recent fallback events endpoint (Day 49).

    - Reads provider breaker states without mutating internal state or consuming recovery probes.
    - Returns up to the 20 most recent cross-provider fallback events (retries excluded),
      scoped strictly to the authenticated tenant (global for admins).
    - Note: Circuit breaker state is stored per worker process in memory.
    """
    effective_tenant = _resolve_stats_tenant(auth_ctx, tenant_id)
    cfg = load_yaml_config()
    configured_providers = list(cfg.providers.keys()) or ["groq", "gemini", "ollama", "mock"]

    snapshots = get_breaker_snapshots(
        provider_names=configured_providers,
        default_failure_threshold=cfg.reliability.circuit_breaker_failure_threshold,
        default_recovery_timeout=cfg.reliability.circuit_breaker_recovery_timeout,
    )
    fallback_events = get_recent_fallback_events(
        db=db,
        limit=limit,
        tenant_id=effective_tenant,
    )

    return BreakersStatsResponse(
        breakers=[BreakerStateResponse(**snap) for snap in snapshots],
        fallback_events=[FallbackEventResponse(**ev.model_dump()) for ev in fallback_events],
    )
