# ModelMux

[![CI](https://github.com/Ayushcv-46/ModelMux/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Ayushcv-46/ModelMux/actions/workflows/ci.yml)

**ModelMux** is an async, multi-provider LLM gateway (`Mock`, `Ollama`, `Gemini`, `Groq`) built with FastAPI, SQLAlchemy, Redis, PostgreSQL, and Chart.js. It serves native chat at `POST /v1/chat` and supports basic OpenAI-style text chat at `POST /v1/chat/completions`.

- **Resilient routing:** priority, round-robin, and explicit-model strategies with bounded retries, exponential backoff + jitter, per-provider timeouts, fallback chains, and circuit breakers.
- **Safety & tenancy:** SHA-256-hashed API keys, atomic Redis + Lua token-bucket rate limiting, tenant-scoped exact-match caching, payload caps, and sanitized error logs.
- **Measured reliability:** `50`/`100`/`200`-user PostgreSQL load tests (`0%` errors after eliminating a `QueuePool` deadlock), circuit-breaker fail-fast (`p50` `640 ms → 22 ms`), and full GitHub Actions CI (`279` tests passing against live PostgreSQL `16` + Redis `7` + Docker smoke test).

## Using an OpenAI-compatible client

Set the client's base URL to `http://127.0.0.1:8080/v1`, supply a **ModelMux tenant key** as its API key, and select a configured model such as `mock-1`. The client appends `/chat/completions`. Both chat formats share rate limits, cache entries, routing, retries, fallback, circuit breakers, request logs and cost accounting.

Phase 1 accepts one non-streaming text choice, system/user/assistant messages, temperature (0–2), and either token-limit spelling (`max_tokens` or `max_completion_tokens`, 1–4096, default 256). The limit is passed to the provider. Mock returns a canned reply and estimates tokens by word count. For the Financial Research Agent's Phase 2 integration, **remove `top_p`**, including any value in `model_kwargs`. The gateway's current provider adapters do not forward it. Streaming, tools, multimodal parts, native structured outputs and other extra parameters produce validation errors.

See the [PowerShell and ChatOpenAI examples](docs/examples.md#openai-compatible-text-chat) for a request, response fields and finish-reason limitations.

## Dashboard Preview

![ModelMux Gateway Dashboard](docs/dashboard.png)

*Live view of `http://127.0.0.1:8080/dashboard` showing `9,001` recorded Mock requests, `184` real outage errors, `10` Redis cache hits (`0.1%`, `$0.00` billed), hourly request volume, and provider p50/p95 latency (zero secrets or error banners exposed; `Admin Secret` is masked).*

---

## Quickstart (Mock-Only — No External API Keys Needed)

A fresh clone runs out-of-the-box using `config.mock.yaml` — no Gemini key, Groq key, or Ollama installation required.

### 1. Clone and configure `.env`
```powershell
git clone https://github.com/Ayushcv-46/ModelMux.git
cd ModelMux
Copy-Item .env.example .env
```
Open `.env` and set strong local values for `ADMIN_SECRET` and `POSTGRES_PASSWORD` (never commit `.env`).

### 2. Start ModelMux, PostgreSQL, and Redis
```powershell
docker compose up -d --build
docker compose ps
```
Wait until `modelmux-postgres`, `modelmux-redis`, and `modelmux-app` all show **`healthy`**.

### 3. Seed the demo API key (idempotent)
```powershell
docker compose exec app python scripts/seed_demo.py
```
Copy the printed `mm_...` key (shown **once**; only its SHA-256 hash is stored in PostgreSQL). Re-running is a safe no-op.

### 4. Make your first API calls
```powershell
# Health check (reports ok/degraded and Redis status)
curl.exe -s http://127.0.0.1:8080/health

# Mock chat request (replace <YOUR_DEMO_API_KEY>)
curl.exe -i -X POST http://127.0.0.1:8080/v1/chat `
  -H "Authorization: Bearer <YOUR_DEMO_API_KEY>" `
  -H "Content-Type: application/json" `
  -d "{\"messages\":[{\"role\":\"user\",\"content\":\"Hello ModelMux!\"}],\"temperature\":0}"
```
Repeat the `temperature: 0` call to see `"cache_hit": true` and millisecond latency. More examples (auth failures, history search, stats endpoints, throttling, admin key management) are in [docs/examples.md](docs/examples.md).

### 5. Open the UI & Docs
- **Dashboard:** `http://127.0.0.1:8080/dashboard`
- **Swagger UI:** `http://127.0.0.1:8080/docs`
- **Health Check:** `http://127.0.0.1:8080/health`

### 6. Switch to Live Providers (Optional)
In `.env`, set `CONFIG_PATH=config.yaml`, provide `GROQ_API_KEY`, `GEMINI_API_KEY`, and/or `OLLAMA_BASE_URL`, then run:
```powershell
docker compose up -d app
```

### 7. Safe Shutdown (Preserves Data Volumes)
```powershell
docker compose down
```
> Only run `docker compose down -v` if you intentionally want to **delete** persisted PostgreSQL and Redis data.

---

## Architecture & Request Lifecycle

```mermaid
flowchart LR
    Client["Client App\n(API Key + JSON)"] --> Auth["1. Auth\n(SHA-256 API Key,\nTenant + Request ID)"]
    Auth --> RL["2. Rate Limit\n(Redis + Lua\nToken Bucket)"]
    RL --> Cache["3. Cache\n(Exact-Match SHA-256\nTTL, temp <= 0)"]
    Cache -->|Miss| Router["4. Router\n(Priority / Round-Robin /\nExplicit Model)"]
    Cache -->|Hit| Resp["Response\n(cache_hit=true)"]
    Router --> Rel["5. Reliability\n(Timeout, Retry + Jitter,\nFallback, Circuit Breaker)"]
    Rel --> Mock["Mock"]
    Rel --> Ollama["Ollama"]
    Rel --> Gemini["Gemini"]
    Rel --> Groq["Groq"]
    Rel --> Resp

    RL -.-> Redis[("Redis 7\nLimits + Cache")]
    Cache -.-> Redis
    Auth -.-> PG[("PostgreSQL 16\nKeys + Request Logs")]
    Resp -.-> PG
    PG -.-> Dash["Dashboard / Stats API\n(p50/p95/p99, Cost, Breakers)"]
```

### 6-Step Request Flow
1. **Authenticate (`app/auth.py`):** Verifies `Authorization: Bearer <key>` (or `X-API-Key`) against SHA-256 hashes in `api_keys`. Assigns `tenant_id` and `X-Request-Id`, calls `db.expunge(record)`, and immediately closes the auth DB session so no connection sits `idle in transaction` across async awaits.
2. **Rate limit (`app/ratelimit/`):** Executes an atomic Redis + Lua token-bucket script (`bucket.lua`) per key. Exhausted keys increment `throttled_count` and return HTTP `429` with `Retry-After` and `X-RateLimit-Remaining: 0` before caching, routing, or provider calls.
3. **Cache check (`app/cache/response_cache.py`):** Deterministic requests (`temperature <= 0` or `force_cache: true`) check Redis using a SHA-256 digest of `{tenant_id, provider, model, temperature, max_tokens, messages}`. Hits return immediately with `cache_hit: true` and `cost_usd: 0.0`.
4. **Route (`app/routing/`):** Picks compatible candidate providers using `priority`, `round_robin`, or `explicit` model mapping from YAML config.
5. **Execute with reliability (`app/reliability/`):** Applies a hard total deadline, bounded retries with exponential backoff + jitter, cross-provider fallback, and per-provider circuit breakers (`CLOSED` → `OPEN` → `HALF-OPEN`). Errors and raw credentials are sanitized before returning or logging.
6. **Persist & observe (`app/db.py`, `app/stats/`):** Writes sanitized `RequestLog` records (provider, model, status, latency, tokens, cost, routing decision, attempt history) to PostgreSQL/SQLite. Measured values power `/v1/requests`, `/v1/stats/*`, and `/dashboard`.

### Tenant Security Highlights
- Plaintext API keys are returned **once** at creation; only SHA-256 digests are persisted.
- History (`/v1/requests`), key stats (`/v1/stats/keys`), summary/provider/timeseries stats, and cache keys are **strictly tenant-scoped**; global aggregates require `ADMIN_SECRET`.
- Request-size caps (`MAX_MESSAGES=100`, `MAX_MESSAGE_CHARS=32000`, `MAX_TOTAL_CONTENT_CHARS=100000`) and secret redaction for URLs and provider errors. See [docs/security_checklist.md](docs/security_checklist.md).

---

## Engineering Trade-Offs

| Decision | Choice Made | Why / Trade-Off Accepted |
|---|---|---|
| **Redis failure policy** | Independent switches; default **`fail_open`** (opt-in **`fail_closed`**) | Keeps the gateway available (cache treated as miss; rate limiter falls back to per-process `InMemoryRateLimiter` at startup or allows transient mid-request errors). Switch `rate_limit.failure_policy: fail_closed` for strict multi-instance billing/quota enforcement (returns HTTP `503`). See [docs/decisions.md](docs/decisions.md). |
| **Caching strategy** | **Exact-match SHA-256 only** (no semantic cache) | Zero risk of unsafe false-positive or cross-tenant cache hits. Misses paraphrases, which is acceptable for a gateway where correctness and privacy come first. |
| **SQLite vs. PostgreSQL** | **SQLite** for local/unit tests, **PostgreSQL 16** for Compose/CI/prod | SQLite keeps local development and unit tests zero-dependency and fast. PostgreSQL (`psycopg` v3) provides production concurrency, durability, and real pool/transaction testing. |
| **Circuit-breaker state** | **Per-worker in-memory** registry | Simple, zero-latency reads with no extra Redis hop on every request. In multi-replica deployments, each worker tracks its own breaker state independently (documented on `GET /v1/stats/breakers`). |
| **DB connection lifecycle** | **Close auth `Session` before async waits** (Day 56) | Releasing the connection inside `get_current_api_key` and before `await` eliminates `QueuePool` deadlocks without inflating pool size, shifting the bottleneck from 15-connection deadlock to single-worker event-loop CPU (~`45 RPS`). |

---

## Measured Load-Test Results

Tested with Locust (`2.49.0`) against Docker Compose (`modelmux-app` + `postgres:16-alpine` + `redis:7-alpine`, single Uvicorn worker, `MockProvider` uniform delay `200–1000 ms`, `temperature: 0.7` to bypass cache, `rate_limit=10000`) on **AMD Ryzen 5 7520U (4C/8T), 15.2 GB RAM, Windows 11, Docker Engine 29.10.2**.

Full methodology, machine specs, and stage separation are in [loadtests/results.md](loadtests/results.md).

### Healthy vs. Primary-Provider-Down Outage (10 Users, `config.mock.yaml`)
| Scenario | Users | Reqs | Failures | RPS | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Healthy (`MOCK_FAILURE_RATE=0.0`) | 10 | 136 | 0 (0.00%) | 4.6 | 640 | 1000 | 1000 |
| Outage (`MOCK_FAILURE_RATE=1.0`) | 10 | 175 | 175 (100.00%) | 6.4 | **22** | **79** | 1600 |

After the initial retries (`p99=1600 ms`, `max=1962 ms`) trip the circuit breaker `OPEN`, fail-fast drops **p50 by ~29×** (`640 ms → 22 ms`) and **p95 by ~12.7×** (`1000 ms → 79 ms`).

### Day 56 Fix — Release Auth DB Session Before Async Waits (`QueuePool` Unchanged at `5 + 10`)
| Stage / Run | Users | Spawn | Mode | Reqs | Failures | RPS | p50 (ms) | p95 (ms) | p99 (ms) | `/health` |
|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---|
| Original unfixed (Day 55) | 50 | 10 /s | Web UI | 0 | Deadlocked (`QueuePool` 30s timeout) | 0.0 | Timeout | Timeout | Timeout | `unhealthy` |
| Intermediate v1 (`chat()` only) | 50 | 10 /s | Headless 30s | 661 | 0 (0.00%) | 21.94 | 660 | 1100 | 1300 | `ok` |
| Intermediate v1 (`chat()` only) | 100 | 20 /s | Headless 30s | 0 | Stalled (`15` `idle in transaction`) | 0.00 | — | — | — | Timed out |
| **Final v3** (auth + `chat()`) | **50** | 10 /s | Headless 30s | **649** | **0 (0.00%)** | **21.70** | 680 | 1000 | 1200 | `ok` |
| **Final v3** (auth + `chat()`) | **100** | 20 /s | Headless 30s | **1,241** | **0 (0.00%)** | **41.20** | 790 | 1200 | 1500 | `ok` |
| **Final v3** (auth + `chat()`) | **200** | 40 /s | Headless 30s | **1,370** | **0 (0.00%)** | **45.35** | 2600 | 3100 | 3300 | `ok` |

*Note: Original `50`-user deadlock was captured in the Web UI (not a 30s headless run); intermediate v1 vs. final v3 use identical 30s headless workloads. Automated regression test [tests/test_pg_concurrency.py](tests/test_pg_concurrency.py) reproduces the unfixed deadlock on `HEAD` and passes in `3.51s` on final v3.*

---

## CI, Testing & Verification

Every push to `main` and every pull request runs [.github/workflows/ci.yml](.github/workflows/ci.yml) on `ubuntu-latest` with live **`postgres:16-alpine`** and **`redis:7-alpine`** service containers (no external LLM credentials required):
1. **`ruff check .`** and **`ruff format --check .`** (config in [pyproject.toml](pyproject.toml)).
2. **`pytest -v -rs`** — **`279` tests passing, `0` skipped** (includes live PostgreSQL round-trip, Day 56 concurrency regression, and live Redis limiter/cache integration tests).
3. **Docker build & container smoke test** — builds `Dockerfile`, connects `modelmux-ci` to live PostgreSQL + Redis, seeds a key inside the container, and runs [scripts/smoke_test.py](scripts/smoke_test.py) with `--require-redis` (`/health` `ok`/`up`, `401` unauth, `200` Mock, `X-RateLimit-Remaining`, cache `miss -> hit`).

### Local Test & Lint Commands
```powershell
# Default suite (SQLite; live PG/Redis integration tests skip cleanly)
.\venv\Scripts\python.exe -m pytest -rs

# Ruff lint & format checks
.\venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\venv\Scripts\ruff.exe check .
.\venv\Scripts\ruff.exe format --check .

# Live PostgreSQL + Redis integration tests
$env:TEST_DATABASE_URL = "postgresql+psycopg://modelmux:<PASSWORD>@127.0.0.1:5432/modelmux"
$env:TEST_REDIS_URL = "redis://127.0.0.1:6379/0"
.\venv\Scripts\python.exe -m pytest tests/test_db_postgres_compat.py tests/test_pg_concurrency.py tests/test_redis_integration.py -v
Remove-Item Env:TEST_DATABASE_URL, Env:TEST_REDIS_URL
```

### Load Testing (Locust)
```powershell
docker compose exec app python scripts/seed_demo.py --name loadtest-key --tenant loadtest --rate-limit 10000
$env:MODELMUX_API_KEY = "<YOUR_LOADTEST_API_KEY>"
.\venv\Scripts\locust.exe -f loadtests/locustfile.py --host http://127.0.0.1:8080
```
Open `http://127.0.0.1:8089` (start with `10` users, spawn rate `2`). See [loadtests/locustfile.py](loadtests/locustfile.py) and [loadtests/results.md](loadtests/results.md).

---

## Standalone Docker Build & Run
```powershell
docker build -t modelmux:latest .
docker run -d --name modelmux -p 8000:8000 -e CONFIG_PATH=config.mock.yaml -e ADMIN_SECRET=change-me-in-production modelmux:latest
docker exec modelmux whoami   # outputs: appuser
docker inspect --format "{{.State.Health.Status}}" modelmux
docker stop modelmux; docker rm modelmux
```

## Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `CONFIG_PATH` | `config.mock.yaml` (Compose) / `config.yaml` (code) | Routing & pricing YAML config file |
| `MOCK_FAILURE_RATE` | `0.0` | Optional fault-injection rate (`0.0–1.0`) for Mock outage demos |
| `DATABASE_URL` | `sqlite:///./modelmux.db` | SQLAlchemy URL (`sqlite:///...` or `postgresql+psycopg://...`) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis URL for rate limiting and response caching |
| `ADMIN_SECRET` | `modelmux-admin-secret-dev` | Secret for `/admin/*` and global stats access (override in `.env`) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | `modelmux` / `modelmux_dev_password` / `modelmux` | Compose PostgreSQL settings |
| `APP_PORT` / `POSTGRES_PORT` / `REDIS_PORT` | `8080` / `5432` / `6379` | Host port mappings for Docker Compose |
| `GEMINI_API_KEY` / `GROQ_API_KEY` / `OLLAMA_BASE_URL` | *(blank)* / *(blank)* / `http://localhost:11434` | Optional live provider credentials |

## Documentation Map
- [docs/demo_and_resume.md](docs/demo_and_resume.md) — verified resume bullets and interview Q&A (Day 60)
- [docs/examples.md](docs/examples.md) — ready-to-run `curl` calls for auth, chat, caching, throttling, history, and stats
- [docs/decisions.md](docs/decisions.md) — ADR-001 on independent Redis `fail_open` / `fail_closed` policies
- [docs/security_checklist.md](docs/security_checklist.md) — Day 50 tenant isolation, payload caps, and error sanitization audit
- [loadtests/results.md](loadtests/results.md) — full Day 55/56 methodology, machine specs, and before/after tables
- [loadtests/locustfile.py](loadtests/locustfile.py) — Locust load-test scenario
