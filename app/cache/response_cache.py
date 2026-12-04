"""
Deterministic Cache Key Builder (Day 38).

Builds tenant-scoped, provider- and model-aware SHA-256 cache keys from:
- tenant_id (cache isolation across tenants)
- provider (normalized provider name)
- model (exact model version or requested model)
- messages (ordered role/content list)
- temperature (normalized float)
- max_tokens (int)
"""

import hashlib
import json

from app.schemas import ChatRequest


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
