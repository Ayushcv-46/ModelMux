# Architecture Decision Records (ADRs)

## ADR-001: Independent Redis Failure Policies for Rate Limiting and Response Caching (Day 40)

### Context
ModelMux uses Redis for two distinct gateway responsibilities:
1. **Per-key atomic token-bucket rate limiting** (`app/ratelimit/bucket.lua`, `RateLimiter`)
2. **Exact-match response caching** (`app/cache/response_cache.py`, `ResponseCache`)

When Redis is unavailable at startup or drops mid-request during an active call, failing both subsystems the same way forces an unnecessary trade-off between **gateway availability** and **upstream LLM quota protection**.

### Decision
Expose **independent configuration switches** in `config.yaml` (`AppConfig`):

```yaml
rate_limit:
  failure_policy: fail_open   # options: fail_open, fail_closed

cache:
  enabled: true
  ttl_seconds: 300
  failure_policy: fail_open   # options: fail_open, fail_closed
```

#### 1. Response Cache Policy — Default: `fail_open`
- **Reasoning:** Response caching is a latency and cost optimization, not a correctness or security boundary. If Redis is stopped or errors on `get`/`set`, treating reads as misses and skipping writes lets the gateway serve requests normally through the provider routing and fallback chain.
- **When to switch to `fail_closed`:** Only in strict cost-capped or cache-only test environments where hitting upstream LLMs on a cache outage is unacceptable (returns HTTP `503`).

#### 2. Rate Limiter Policy — Default: `fail_open` (with `fail_closed` switch for strict quota enforcement)
- **Reasoning for `fail_open` default:**
  - Keeps ModelMux aligned with its zero-dependency mock quickstart goal (*a fresh clone runs without requiring external services*).
  - When Redis is absent at startup, `get_rate_limiter` falls back to `InMemoryRateLimiter` for single-instance protection; when Redis drops mid-request, transient Redis exceptions are logged and traffic is allowed through rather than failing all healthy LLM calls with `503`.
- **Trade-off accepted:** In a multi-instance deployment, `fail_open` means global per-key limits are temporarily unenforced while Redis is down, risking higher upstream provider spend during an outage.
- **When to switch to `fail_closed`:** In production deployments with strict tenant billing or tight paid LLM API quotas where unthrottled bursts cannot be tolerated. With `rate_limit.failure_policy: fail_closed`, any Redis unavailability (at startup or mid-request) immediately returns HTTP `503 Service Unavailable` before cache lookup, routing, or provider execution.

### Operational Behavior Summary

| Subsystem | Redis State | `fail_open` Behavior | `fail_closed` Behavior |
|---|---|---|---|
| **Cache** (`get` / `set`) | Down at startup or mid-request | Log warning; treat `get` as miss, skip `set`, serve via provider (`200 OK`) | Reject with HTTP `503` |
| **Rate Limiter** | Down at startup (`redis is None`) | Fall back to per-process `InMemoryRateLimiter` (`200 OK` within local limit) | Reject with HTTP `503` before routing/providers |
| **Rate Limiter** | Drops mid-request (`RedisError`) | Log warning; bypass Redis check for that request (`200 OK`) | Reject with HTTP `503` before routing/providers |
