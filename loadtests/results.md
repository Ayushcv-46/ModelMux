# ModelMux Load-Test Baseline Results (Day 55)

Measured **before** Day 56 performance fixes. All numbers below come directly from actual Locust runs against the local Docker Compose stack (`app` + `postgres` + `redis`), with the Day 54 SQLite smoke test noted separately for reference.

---

## 1. Environment & Machine Specs

| Component | Value |
|---|---|
| Host OS | Microsoft Windows 11 Home Single Language (`10.0.26300`) |
| CPU | AMD Ryzen 5 7520U (4 cores / 8 logical processors) |
| RAM | 15.2 GB |
| Docker Engine | `29.10.2` (no container CPU/memory caps: `NanoCpus=0`, `Memory=0`) |
| App Runtime | Python `3.13.0`, Uvicorn single worker (`0.0.0.0:8000`, host port `8080`) |
| Database | PostgreSQL `16.16` (`postgres:16-alpine`), SQLAlchemy default `QueuePool(size=5, max_overflow=10, timeout=30s)` |
| Cache & Rate Limiter | Redis `7.4.12` (`redis:7-alpine`), `rate_limit.failure_policy: fail_open`, `cache.enabled: true` |
| Load Generator | Locust `2.49.0` (Web UI, running on same host) |

## 2. Workload & Request Mix

- **Scenario file:** [locustfile.py](locustfile.py)
- **Endpoint:** `POST /v1/chat` (`100%` of requests)
- **Provider config:** `CONFIG_PATH=config.mock.yaml` (`priority: [mock]`, `MockProvider` uniform delay `200–1000 ms`, `max_attempts: 2`, `circuit_breaker_failure_threshold: 3`, `circuit_breaker_recovery_timeout: 30.0s`)
- **Request payload:** `temperature: 0.7` (bypasses Redis exact-match caching so every healthy call exercises the provider), `max_tokens: 128`, 6 rotating realistic prompts, unique `X-Request-Id` header
- **User pacing:** `wait_time = between(1.0, 2.0)` seconds
- **Auth & Rate Limiting:** Dedicated `loadtest-key` (`tenant=loadtest`, `rate_limit=10000 req/min`) to avoid HTTP `429` throttling distortion

---

## 3. Healthy Baseline (`MOCK_FAILURE_RATE=0.0`, Docker Compose + PostgreSQL)

| Users | Spawn Rate | Total Reqs | Failures | RPS | Avg (ms) | p50 (ms) | p95 (ms) | p99 (ms) | Min / Max (ms) | Source |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 10 | 2 /s | 136 | 0 (0.00%) | 4.6 | 622.65 | 640 | 1000 | 1000 | 236 / 1032 | Locust UI **Statistics** |
| 25 | 5 /s | —* | 0 (0.00%) | 11.9 | —* | ~620–640 | ~990–1000 | —* | —* | Locust UI **Charts** |
| 50 | 10 /s | 0 completed | Hung (100% stalled) | 0.0 | Timeout | Timeout | Timeout | Timeout | — | Deadlock → `QueuePool` 30s timeout; `/health` timed out (`unhealthy`) |

*\*The `25`-user run was captured from the Locust **Charts** tab rather than the **Statistics** tab, so exact total request count, average, p99, and min/max are not recorded here.*

**Earlier reference run (Day 54 — local Uvicorn + SQLite + throwaway Redis, headless 25s):**
- `10` users (spawn `2/s`): `108` reqs, `0 (0.00%)` failures, `4.36 req/s`, avg `612 ms`, p50 `600 ms`, p95 `1000 ms`, p99 `1000 ms`, min `233 ms`, max `1032 ms`.
- Healthy `10`-user performance is consistent across SQLite (`4.36 RPS`, p50 `600 ms`) and PostgreSQL (`4.6 RPS`, p50 `640 ms`).

---

## 4. Primary-Provider-Down Outage Baseline (`MOCK_FAILURE_RATE=1.0`, Docker Compose + PostgreSQL)

With `MOCK_FAILURE_RATE=1.0`, every upstream call to `mock` fails (no fallback provider is listed in `config.mock.yaml`). After the first 3 failures trip the circuit breaker `OPEN`, subsequent requests fail fast without sleeping through the Mock delay or retrying.

| Users | Spawn Rate | Total Reqs | Failures | RPS | Avg (ms) | p50 (ms) | p95 (ms) | p99 (ms) | Min / Max (ms) | Avg Size |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 10 | 2 /s | 175 | 175 (100.00%) | 6.4 | 75.85 | 22 | 79 | 1600 | 19 / 1962 | 111.83 B |

**Healthy vs. Outage comparison at `10` users:**
- **p50 latency:** `640 ms` (healthy) → **`22 ms`** (outage fail-fast, **~29× faster**)
- **p95 latency:** `1000 ms` (healthy) → **`79 ms`** (outage fail-fast, **~12.7× faster**)
- **p99 / Max latency:** `1600 ms` / `1962 ms` reflects the initial requests before the breaker opened (`max_attempts: 2` + backoff).
- **RPS:** `4.6` (healthy) → **`6.4`** (outage fails fast instead of waiting on `200–1000 ms` provider latency).
- **Average response body:** `148.91 B` (healthy Mock JSON) → `111.83 B` (sanitized error JSON).

---

## 5. Key Finding — Breaking Point & Root Cause (Target for Day 56)

At **50 concurrent users**, `modelmux-app` flipped to **`unhealthy`**, stopped answering `/health`, and logged:

```text
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached,
connection timed out, timeout 30.00
```

**Why `25` users succeeded while `50` users deadlocked (Little's Law):**
- At `25` users: `11.9 req/s × 0.62 s ≈ 7.4` average concurrent in-flight requests → stayed **below** SQLAlchemy's default `15`-connection pool limit (`pool_size=5 + max_overflow=10`).
- At `50` users: expected average in-flight requests reach `~14.6`, so bursts **exceed `15`**.
- **Root cause:** `async def get_current_api_key` (`app/auth.py`) executes a **synchronous** `db.query(ApiKey)` directly on the single asyncio event loop, and FastAPI keeps that `Session` open via `Depends(get_db)` across the entire `await` on the LLM provider. Once connection #16 blocks waiting 30s for `QueuePool`, the event loop freezes so the first 15 requests cannot finish and return their connections — causing a self-inflicted deadlock.

*Day 56 should fix this root cause (change one variable at a time) and re-run the exact same `25` / `50` / `100`-user test to produce a before/after table.*

---

## 6. Reproducibility Commands

```powershell
# Healthy baseline (stack defaults to MOCK_FAILURE_RATE=0.0)
docker compose up -d --build app
$env:MODELMUX_API_KEY = "<YOUR_LOADTEST_API_KEY>"
.\venv\Scripts\locust.exe -f loadtests/locustfile.py --host http://127.0.0.1:8080

# Forced-failure outage run (in a second PowerShell window)
$env:MOCK_FAILURE_RATE = "1.0"
docker compose up -d --force-recreate app

# Restore healthy mode
Remove-Item Env:MOCK_FAILURE_RATE -ErrorAction SilentlyContinue
docker compose up -d --force-recreate app
```

---

## 7. Limitations
- Single Uvicorn worker on the same laptop running Locust, Docker Desktop, PostgreSQL, and Redis.
- Mock provider latency is uniformly distributed (`200–1000 ms`), so healthy `p50`/`p95` reflect simulated delay until concurrency hits the DB pool bottleneck.
- Formal `40`-user and repeated multi-run `25`-user statistics were not captured; Day 56 should capture exact **Statistics** / CSV exports for every concurrency step before and after the fix.
