# ModelMux — 2-Minute Demo Script, Resume Bullets & Interview Guide (Day 60)

All commands, numbers, and claims below are grounded in real measurements recorded in this repository ([loadtests/results.md](../loadtests/results.md), [docs/dashboard.png](dashboard.png), and GitHub Actions CI run `#4` on `main`).

---

## 1. Two-Minute Live Demo Script

### Pre-Recording Setup (before hitting Record)
```powershell
docker compose up -d --build
docker compose ps   # wait until app, postgres, and redis are healthy

# Seed one normal key (60 req/min) and one tight key (2 req/min) for the 429 demo
docker compose exec app python scripts/seed_demo.py --name demo-video-key --tenant demo-video --rate-limit 60
docker compose exec app python scripts/seed_demo.py --name throttle-demo-key --tenant throttle-demo --rate-limit 2
```
Export both keys in your recording terminal (never show `.env` or secrets on screen):
```powershell
$env:DEMO_KEY = "<PASTE_DEMO_VIDEO_KEY>"
$env:THROTTLE_KEY = "<PASTE_THROTTLE_DEMO_KEY>"
```
Have two browser tabs ready: `http://127.0.0.1:8080/dashboard` (authenticated with `Admin Secret`) and `https://github.com/Ayushcv-46/ModelMux/actions`.

### Beat-by-Beat Script (`0:00` – `2:00`)

#### `0:00–0:20` — Startup & Health
*"ModelMux is an async multi-provider LLM gateway running FastAPI, PostgreSQL 16, and Redis 7 in Docker Compose."*
```powershell
docker compose ps
curl.exe -s http://127.0.0.1:8080/health
```
Show: all 3 containers **`healthy`**, `{"status":"ok","redis":"up"}`.

#### `0:20–0:40` — Successful Request with Correlation ID
*"Every request gets a correlation ID, SHA-256 key auth, and atomic Redis rate-limit headers."*
```powershell
curl.exe -i -X POST http://127.0.0.1:8080/v1/chat `
  -H "Authorization: Bearer $env:DEMO_KEY" `
  -H "X-Request-Id: demo_001" `
  -H "Content-Type: application/json" `
  -d "{\"messages\":[{\"role\":\"user\",\"content\":\"Explain circuit breakers in one line.\"}],\"temperature\":0}"
```
Point out: HTTP `200`, `X-RateLimit-Remaining`, `"provider":"mock"`, `"cache_hit":false`.

#### `0:40–1:00` — Repeat Call: Exact-Match Cache Hit vs. Miss
*"Repeating the same deterministic prompt skips the provider via our tenant-scoped SHA-256 Redis cache."*
```powershell
curl.exe -s -X POST http://127.0.0.1:8080/v1/chat `
  -H "Authorization: Bearer $env:DEMO_KEY" `
  -H "X-Request-Id: demo_002" `
  -H "Content-Type: application/json" `
  -d "{\"messages\":[{\"role\":\"user\",\"content\":\"Explain circuit breakers in one line.\"}],\"temperature\":0}"
```
Point out: `"cache_hit":true`, sub-millisecond/low-ms latency (vs. `200–1000 ms` Mock miss), billed at `$0.000000` on the dashboard.

#### `1:00–1:20` — Rate Limiting (`HTTP 429` + `Retry-After`)
*"Using a 2 req/min key, the third burst call is rejected atomically by Redis + Lua before touching routing or providers."*
```powershell
1..3 | ForEach-Object {
  curl.exe -s -o NUL -w "Call $_ -> HTTP %{http_code}`n" -X POST http://127.0.0.1:8080/v1/chat `
    -H "Authorization: Bearer $env:THROTTLE_KEY" `
    -H "Content-Type: application/json" `
    -d "{\"messages\":[{\"role\":\"user\",\"content\":\"Burst check $_\"}],\"temperature\":0.7}"
}
curl.exe -i -X POST http://127.0.0.1:8080/v1/chat `
  -H "Authorization: Bearer $env:THROTTLE_KEY" `
  -H "Content-Type: application/json" `
  -d "{\"messages\":[{\"role\":\"user\",\"content\":\"Show 429 headers\"}],\"temperature\":0.7}"
```
Point out: `HTTP 429 Too Many Requests`, `Retry-After`, `X-RateLimit-Remaining: 0`.

#### `1:20–1:40` — Forced Outage & Circuit Breaker (`OPEN`)
*"Now I inject 100% Mock provider failures to show bounded retries and the circuit breaker opening."*
```powershell
$env:MOCK_FAILURE_RATE = "1.0"
docker compose up -d --force-recreate app
# After ~4s when /health is ok, fire 5 requests to trip threshold=3
1..5 | ForEach-Object {
  curl.exe -s -o NUL -w "Call $_ -> HTTP %{http_code} (%{time_total}s)`n" -X POST http://127.0.0.1:8080/v1/chat `
    -H "Authorization: Bearer $env:DEMO_KEY" `
    -H "Content-Type: application/json" `
    -d "{\"messages\":[{\"role\":\"user\",\"content\":\"Outage test $_\"}],\"temperature\":0.7}"
}
curl.exe -s -H "X-Admin-Secret: modelmux-admin-secret-dev" http://127.0.0.1:8080/v1/stats/breakers
```
Refresh `/dashboard` to show the **`mock` badge flipped to `OPEN`**, then restore healthy mode:
```powershell
Remove-Item Env:MOCK_FAILURE_RATE -ErrorAction SilentlyContinue
docker compose up -d --force-recreate app
```
*(In our Day 55 10-user outage benchmark, fail-fast dropped `p50` from `640 ms` → `22 ms` and `p95` from `1000 ms` → `79 ms`.)*

#### `1:40–2:00` — Dashboard, Benchmarks & Green CI
1. Show `/dashboard`: `9,001` recorded requests, error rate, cache hits (`0–1 ms` `HIT` vs. `622–890 ms` `MISS`), provider p50/p95 bars, per-key cost table, and breaker state.
2. Flash the README Day 56 before/after table (`50` users: `QueuePool` deadlock → `649` reqs at `21.70 RPS`, `0%` errors; `100` users: `1,241` reqs at `41.20 RPS`, `0%` errors; `200` users: `1,370` reqs at `45.35 RPS`, `0%` errors).
3. Flash GitHub Actions `CI #4`: green badge, Ruff lint/format, `279` pytest tests (`0` skipped against live PostgreSQL `16` + Redis `7`), and Docker container smoke test.

*(Optional cleanup after recording: `docker compose down` — keeps volumes intact.)*

---

## 2. Resume Bullets (Verified Numbers Only)

**Full 4-bullet project entry:**
> **ModelMux — Async Multi-Provider LLM Gateway** | *Python, FastAPI, PostgreSQL, Redis, Docker, GitHub Actions*
> - Built an async LLM gateway unifying **4 providers** (`Mock`, `Ollama`, `Gemini`, `Groq`) behind `POST /v1/chat` with priority/round-robin/explicit routing, bounded retries with exponential backoff + jitter, fallback chains, and per-provider circuit breakers — cutting 10-user simulated-outage fail-fast latency **~29× at p50** (`640 ms → 22 ms`) and **~12.7× at p95** (`1000 ms → 79 ms`).
> - Implemented tenant-isolated security with SHA-256-hashed API keys, atomic **Redis + Lua token-bucket** rate limiting (`HTTP 429` + `Retry-After`), exact-match TTL caching (`622–890 ms` miss → `0–1 ms` hit on dashboard demo, `$0.00` billed), payload caps, and sanitized request/attempt logging.
> - Profiled PostgreSQL concurrency with **Locust** and `pg_stat_activity`, resolving a **`QueuePool` (`5 + 10`) deadlock** by detaching and closing auth sessions before async provider awaits — taking **`50` users from `0` completed (deadlock) to `649` reqs (`21.70 RPS`, `0%` errors)**, **`100` users to `1,241` reqs (`41.20 RPS`, `0%` errors)**, and **`200` users to `1,370` reqs (`45.35 RPS`, `0%` errors)** with zero pool-size increase.
> - Containerized the stack with a non-root slim `Dockerfile` and **Docker Compose** (PostgreSQL `16` + Redis `7` health checks) and shipped **GitHub Actions CI** running Ruff lint/format, **`279` pytest tests (`0` skipped)** against live service containers, and a Redis-enabled container smoke test.

**Compact 2-bullet version (for tight one-page resumes):**
> - Built **ModelMux**, a containerized FastAPI/PostgreSQL/Redis LLM gateway (4 providers, Lua token-bucket rate limiting, SHA-256 tenant cache, circuit breakers cutting outage `p50` **`640 → 22 ms`**) with a full Chart.js observability dashboard and reproducible Locust benchmarks.
> - Eliminated a **`QueuePool` (`5 + 10`) deadlock** caught under 50-user load testing by closing auth DB sessions before async awaits (**`0` → `649` reqs / `21.70 RPS` at `50` users, `41.20 RPS` at `100` users, `0%` errors**), backed by a PostgreSQL concurrency regression test and **GitHub Actions CI (`279` passing tests + Docker smoke test)**.

---

## 3. Quick Interview Q&A Cheat Sheet

1. **Why token bucket over fixed window, and why Redis + Lua?**
   Token bucket allows controlled bursts while smoothing steady-state rate (no double-burst boundary spikes). Running the read–refill–decrement–write inside a single Lua script executes atomically in Redis using Redis server `TIME`, preventing race conditions across concurrent requests and workers.
2. **What changes when provider generation is already underway before a timeout?**
   A pre-generation failure (DNS/connect timeout/503 before headers) never billed tokens and is safe to retry. An in-flight read timeout may have already generated and billed tokens, so retrying risks duplicate cost — bounded retries and total deadlines (`total_timeout_seconds`) cap worst-case latency and spend.
3. **How do you prevent cross-tenant cache leaks?**
   Cache keys are SHA-256 digests of canonical JSON containing `tenant_id`, `provider`, `model`, `temperature`, `max_tokens`, and `messages`. Caching is skipped when `temperature > 0` (unless `force_cache=true`), and failures or empty outputs are never cached.
4. **What distinguishes circuit breaker `OPEN` vs. `HALF-OPEN`?**
   `OPEN` rejects calls immediately with zero upstream traffic for `recovery_timeout` (`30s`). After cooldown expires, `HALF-OPEN` lets a single recovery probe through: success closes the breaker, failure re-opens it immediately.
5. **How do retries affect p95 latency and provider quotas?**
   Blind retries multiply traffic during outages (retry storms) and inflate tail latency — visible in our outage run where initial retries hit `p99=1600 ms` (`max=1962 ms`) before the breaker opened and dropped `p95` to `79 ms`.
6. **How did you reproduce and verify your performance fix?**
   Recorded machine specs, request mix, and stage-separated Locust runs (`loadtests/results.md`), confirmed `15` `idle in transaction` connections via `pg_stat_activity`, closed auth DB sessions before async waits without raising pool size, and added `tests/test_pg_concurrency.py` (fails on unfixed `HEAD`, passes in `3.51s` on the fix).
