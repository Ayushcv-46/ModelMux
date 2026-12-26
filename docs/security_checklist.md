# ModelMux Security Review Checklist (Day 50)

## 1. Tenant & Key Isolation
- [x] API keys are generated with `secrets.token_urlsafe(32)` and stored exclusively as 64-character SHA-256 hashes (`api_keys.key_hash`). Plaintext keys are shown once at creation.
- [x] `POST /v1/chat` and `/chat` require an active API key (`401` missing/unknown, `403` revoked).
- [x] Rate-limit buckets are keyed independently per API key ID (`ratelimit:<key_id>`).
- [x] `GET /v1/stats/providers`, `GET /v1/stats/keys`, and `GET /v1/stats/timeseries` require API key or `X-Admin-Secret` (`401` unauthenticated, `403` revoked, `403` cross-tenant `?tenant_id=<other>`).
- [ ] **Known limitation (pre-existing design):** `GET /v1/requests` and `GET /v1/stats/summary` use `get_optional_api_key`, so unauthenticated callers can read global records in local/dev mode. Require `get_stats_auth_context` before exposing these endpoints on the public internet.

## 2. Request-Size Caps (Fixed on Day 50)
- [x] `Message.content`: `1 <= len <= 32,000` characters.
- [x] `ChatRequest.messages`: `1 <= len <= 100` messages.
- [x] Total content across all messages in one `ChatRequest`: `<= 100,000` characters.
- [x] `max_tokens`: `1..4096`; `temperature`: `0..2`.
- [x] Oversized requests fail with HTTP `422` before reaching rate limiting, cache, or upstream providers.

## 3. Safe Cache Keys & Response Caching
- [x] Cache keys are deterministic SHA-256 digests over canonical sorted-key JSON including `tenant_id`, `provider`, `model`, `messages`, `temperature`, and `max_tokens`.
- [x] Caching is skipped when `temperature > 0` unless `force_cache=True`.
- [x] Errors (`ProviderError`) and blank/incomplete responses are never cached.
- [x] Cache outage policy (`fail_open` vs `fail_closed`) is independently configurable in `config.yaml` and documented in `docs/decisions.md`.

## 4. Admin Authorization & Secret Sanitization
- [x] `/admin/keys` and `/admin/keys/revoke` require `ADMIN_SECRET` checked via constant-time `hmac.compare_digest`.
- [x] Global stats aggregates require `X-Admin-Secret` (or `Bearer <ADMIN_SECRET>`).
- [x] **Fixed on Day 50:** `provider_error_handler` and `execute_fallback_chain` now scrub secrets via `sanitize_error_message` / `sanitize_error` before returning HTTP errors or constructing `AllProvidersFailed`.
- [x] **Fixed on Day 50:** `SENSITIVE_PATTERNS` now redacts `mm_...` ModelMux keys, `X-API-Key:`, and `X-Admin-Secret:` in addition to `Bearer`, `sk-`/`gsk_`, `AIza`, and credential query parameters.
- [x] Static dashboard files (`static/dashboard.html`, `static/dashboard.css`) contain no hardcoded secrets and render API data via `textContent` (no `innerHTML` injection).
- [ ] **Operational reminder:** `settings.admin_secret` falls back to `"modelmux-admin-secret-dev"` when `ADMIN_SECRET` is unset in `.env`. Always configure a strong unique `ADMIN_SECRET` in production.

## 5. Prompt & Credential Logging Hygiene
- [x] `RequestLog` stores operational metadata only (`request_id`, `tenant_id`, `api_key_id`, `provider`, `model`, `status`, `latency_ms`, token counts, `cost_usd`, `usage_source`, `cache_hit`, sanitized `attempts`). Raw prompts, completions, and API keys are never persisted.
