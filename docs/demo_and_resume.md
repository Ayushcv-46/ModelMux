# ModelMux — Resume Bullets & Interview Guide (Day 60)

All numbers and claims below are grounded in real measurements recorded in this repository ([loadtests/results.md](../loadtests/results.md), [docs/dashboard.png](dashboard.png), and GitHub Actions CI run `#4` on `main`).

---

## 1. Resume Bullets (Verified Numbers Only)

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

## 2. Quick Interview Q&A Cheat Sheet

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
