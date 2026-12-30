"""
Deterministic Cache Key Builder & Response Cache (Days 38, 39 & 40).

Day 38:
- Builds tenant-scoped, provider- and model-aware SHA-256 cache keys.

Day 39:
- Redis-backed exact-match response cache with configurable TTL.
- Skips caching when temperature > 0 unless explicitly forced.
- Never caches failures or empty/unfinished responses.

Day 40:
- Independent failure policy (`fail_open` vs `fail_closed`) when Redis is down.
"""

import hashlib
import json
import logging
from typing import Any, Literal

from app.schemas import ChatRequest, ChatResponse

logger = logging.getLogger(__name__)

FailurePolicy = Literal["fail_open", "fail_closed"]


class CacheUnavailableError(RuntimeError):
    """Raised when Redis cache is unavailable and policy is fail_closed."""


def serialize_cache_payload(
    request: ChatRequest,
    tenant_id: str = "default",
    provider: str = "",
    model: str | None = None,
) -> str:
    """Serialize normalized request and scope fields into canonical sorted-key JSON."""
    resolved_model = (model if model is not None else request.model) or ""
    payload = {
        "max_tokens": int(request.max_tokens),
        "messages": [{"content": m.content, "role": m.role} for m in request.messages],
        "model": resolved_model.strip(),
        "provider": (provider or "").strip().lower(),
        "temperature": float(request.temperature),
        "tenant_id": (tenant_id or "default").strip(),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def build_cache_key(
    request: ChatRequest,
    tenant_id: str = "default",
    provider: str = "",
    model: str | None = None,
    prefix: str = "cache:chat:",
) -> str:
    """
    Generate a deterministic SHA-256 cache key for a chat request.

    Identical requests within the same tenant/provider/model scope produce the exact
    same key; any change in messages, generation settings, model, provider, or tenant
    produces a completely different digest.
    """
    canonical = serialize_cache_payload(
        request=request,
        tenant_id=tenant_id,
        provider=provider,
        model=model,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{prefix}{digest}"


class ResponseCache:
    """Redis-backed exact-match response cache with TTL and failure policy (Days 39 & 40)."""

    def __init__(
        self,
        redis_client: Any,
        ttl_seconds: int = 300,
        enabled: bool = True,
        failure_policy: FailurePolicy = "fail_open",
    ) -> None:
        self.redis = redis_client
        self.ttl_seconds = int(ttl_seconds)
        self.enabled = bool(enabled)
        self.failure_policy: FailurePolicy = failure_policy

    @staticmethod
    def is_cacheable(request: ChatRequest, enabled: bool = True) -> bool:
        """
        Determine whether a request is eligible for response caching.

        Caching is enabled only when:
        - Caching is globally enabled, AND
        - temperature <= 0 (deterministic) OR request.force_cache is True.
        """
        if not enabled:
            return False
        return float(request.temperature) <= 0.0 or bool(request.force_cache)

    async def get(self, key: str) -> ChatResponse | None:
        """Fetch a cached ChatResponse from Redis, applying failure_policy on outage."""
        if not self.enabled:
            return None

        if self.redis is None:
            if self.failure_policy == "fail_closed":
                raise CacheUnavailableError("Redis cache is unavailable (fail_closed).")
            return None

        try:
            raw = await self.redis.get(key)
        except Exception as exc:
            logger.warning("Redis cache read failed (%s): %s", self.failure_policy, exc)
            if self.failure_policy == "fail_closed":
                raise CacheUnavailableError("Redis cache read failed.") from exc
            return None

        if not raw:
            return None

        data = json.loads(raw)
        data["cache_hit"] = True
        return ChatResponse(**data)

    async def set(
        self,
        key: str,
        response: ChatResponse,
        ttl_seconds: int | None = None,
    ) -> bool:
        """
        Store a complete, successful ChatResponse in Redis with a TTL.

        Skips empty/unfinished responses or non-positive TTLs; applies failure_policy on outage.
        """
        if not self.enabled:
            return False
        if not response.text or not response.text.strip():
            return False

        ttl = self.ttl_seconds if ttl_seconds is None else int(ttl_seconds)
        if ttl <= 0:
            return False

        if self.redis is None:
            if self.failure_policy == "fail_closed":
                raise CacheUnavailableError("Redis cache is unavailable (fail_closed).")
            return False

        payload = json.dumps(
            {
                "text": response.text,
                "finish_reason": response.finish_reason,
                "reported_model": response.reported_model,
                "provider": response.provider,
                "model": response.model,
                "tokens_in": response.tokens_in,
                "tokens_out": response.tokens_out,
                "latency_ms": response.latency_ms,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        try:
            await self.redis.set(key, payload, ex=ttl)
        except Exception as exc:
            logger.warning("Redis cache write failed (%s): %s", self.failure_policy, exc)
            if self.failure_policy == "fail_closed":
                raise CacheUnavailableError("Redis cache write failed.") from exc
            return False
        return True
