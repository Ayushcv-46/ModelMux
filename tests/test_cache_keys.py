"""
Day 38 — Deterministic Cache Key Unit Tests

Verifies:
1. Identical requests produce identical SHA-256 cache keys (stability).
2. Canonical JSON serialization uses sorted keys and normalizes float/int types (0 == 0.0).
3. Small changes in messages, role, model, provider, temperature, max_tokens, or tenant_id
   each produce a distinct cache key (sensitivity & tenant isolation).
"""

import hashlib
import json

from app.cache import build_cache_key, serialize_cache_payload
from app.schemas import ChatRequest, Message


def _make_request(**overrides) -> ChatRequest:
    defaults = {
        "messages": [Message(role="user", content="Explain token buckets briefly.")],
        "model": "llama-3.1-8b-instant",
        "temperature": 0.0,
        "max_tokens": 256,
    }
    defaults.update(overrides)
    return ChatRequest(**defaults)


def test_identical_requests_produce_identical_keys():
    """Key stability: two separate ChatRequest instances with identical values match."""
    req1 = _make_request()
    req2 = _make_request()

    key1 = build_cache_key(req1, tenant_id="tenant-a", provider="groq", model="llama-3.1-8b-instant")
    key2 = build_cache_key(req2, tenant_id="tenant-a", provider="groq", model="llama-3.1-8b-instant")

    assert key1 == key2
    assert key1.startswith("cache:chat:")
    digest = key1.removeprefix("cache:chat:")
    assert len(digest) == 64
    int(digest, 16)  # valid hex


def test_sorted_keys_and_type_normalization():
    """Temperature 0 and 0.0 normalize identically, and JSON keys are sorted."""
    req_int = _make_request(temperature=0)
    req_float = _make_request(temperature=0.0)

    s1 = serialize_cache_payload(req_int, tenant_id="t1", provider="GROQ")
    s2 = serialize_cache_payload(req_float, tenant_id="t1", provider="groq")

    assert s1 == s2
    parsed = json.loads(s1)
    assert list(parsed.keys()) == sorted(parsed.keys())
    assert build_cache_key(req_int, tenant_id="t1", provider="GROQ") == hashlib.sha256(
        s1.encode("utf-8")
    ).hexdigest().join(["cache:chat:", ""])


def test_small_changes_produce_different_keys():
    """Sensitivity: changing any single field produces a different cache key."""
    base_req = _make_request()
    base_key = build_cache_key(base_req, tenant_id="tenant-a", provider="groq")

    # 1. Message content change (1 character)
    k_msg = build_cache_key(
        _make_request(messages=[Message(role="user", content="Explain token buckets briefly")]),
        tenant_id="tenant-a",
        provider="groq",
    )
    # 2. Message role change
    k_role = build_cache_key(
        _make_request(messages=[Message(role="system", content="Explain token buckets briefly.")]),
        tenant_id="tenant-a",
        provider="groq",
    )
    # 3. Model version change
    k_model = build_cache_key(
        _make_request(model="llama-3.3-70b-versatile"),
        tenant_id="tenant-a",
        provider="groq",
    )
    # 4. Temperature change
    k_temp = build_cache_key(
        _make_request(temperature=0.1),
        tenant_id="tenant-a",
        provider="groq",
    )
    # 5. max_tokens change
    k_tokens = build_cache_key(
        _make_request(max_tokens=257),
        tenant_id="tenant-a",
        provider="groq",
    )
    # 6. Provider change
    k_provider = build_cache_key(base_req, tenant_id="tenant-a", provider="gemini")
    # 7. Tenant isolation change
    k_tenant = build_cache_key(base_req, tenant_id="tenant-b", provider="groq")

    variants = [k_msg, k_role, k_model, k_temp, k_tokens, k_provider, k_tenant]
    for variant in variants:
        assert variant != base_key
    # All variants are pairwise distinct
    assert len(set(variants)) == len(variants)


def test_message_order_matters():
    """Reordering messages changes the cache key."""
    r1 = _make_request(
        messages=[
            Message(role="system", content="Be concise."),
            Message(role="user", content="Hi"),
        ]
    )
    r2 = _make_request(
        messages=[
            Message(role="user", content="Hi"),
            Message(role="system", content="Be concise."),
        ]
    )
    assert build_cache_key(r1) != build_cache_key(r2)
