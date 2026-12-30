# ModelMux

[![CI](https://github.com/Ayushcv-46/ModelMux/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Ayushcv-46/ModelMux/actions/workflows/ci.yml)

An async, multi-provider LLM gateway (Mock, Ollama, Gemini, Groq) built with FastAPI, SQLAlchemy, Redis, PostgreSQL, and Chart.js.

## Quickstart (Mock-Only — No External API Keys Needed)

A fresh clone runs out-of-the-box using `config.mock.yaml` — no Gemini key, Groq key, or Ollama installation required.

### 1. Clone and configure `.env`
```powershell
git clone https://github.com/Ayushcv-46/ModelMux.git
cd ModelMux
Copy-Item .env.example .env
```
Open `.env` and replace `ADMIN_SECRET` and `POSTGRES_PASSWORD` with strong local values (never commit `.env`).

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
Copy the printed `mm_...` key (shown **once**; only its SHA-256 hash is stored in PostgreSQL). Re-running the command safely detects the existing key and does not create duplicates.

### 4. Make your first API calls
```powershell
# Health check
curl.exe -s http://127.0.0.1:8080/health

# Mock chat request (replace <YOUR_DEMO_API_KEY>)
curl.exe -i -X POST http://127.0.0.1:8080/v1/chat `
  -H "Authorization: Bearer <YOUR_DEMO_API_KEY>" `
  -H "Content-Type: application/json" `
  -d "{\"messages\":[{\"role\":\"user\",\"content\":\"Hello ModelMux!\"}],\"temperature\":0}"
```
Repeat the `temperature: 0` call a second time to see `"cache_hit": true` and millisecond latency.

More sample calls (auth failure, history search, stats endpoints, rate-limiting demo, admin key management) are in [docs/examples.md](docs/examples.md).

### 5. Open the UI & Docs
- Dashboard: `http://127.0.0.1:8080/dashboard` (paste your demo key or `ADMIN_SECRET` in the top-right bar for charts, key usage, and breaker states)
- Swagger UI: `http://127.0.0.1:8080/docs`
- Health check: `http://127.0.0.1:8080/health`

### 6. Switch to Live Providers (Optional)
In `.env`, change `CONFIG_PATH=config.yaml` and fill in `GROQ_API_KEY`, `GEMINI_API_KEY`, and/or `OLLAMA_BASE_URL`, then run:
```powershell
docker compose up -d app
```

### 7. Safe Shutdown (Preserves Data Volumes)
```powershell
docker compose down
```
> Only run `docker compose down -v` if you intentionally want to **delete** persisted PostgreSQL and Redis data.

---

## Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `CONFIG_PATH` | `config.mock.yaml` (Compose) / `config.yaml` (code) | Routing & pricing YAML config file |
| `DATABASE_URL` | `sqlite:///./modelmux.db` | SQLAlchemy URL (`sqlite:///...` or `postgresql+psycopg://...`) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis URL for rate limiting and response caching |
| `ADMIN_SECRET` | `modelmux-admin-secret-dev` | Secret for `/admin/*` and global stats access |
| `POSTGRES_USER` | `modelmux` | PostgreSQL user for Compose |
| `POSTGRES_PASSWORD` | `modelmux_dev_password` | PostgreSQL password for Compose (override in `.env`) |
| `POSTGRES_DB` | `modelmux` | PostgreSQL database name for Compose |
| `POSTGRES_PORT` | `5432` | Host port mapped to PostgreSQL |
| `REDIS_PORT` | `6379` | Host port mapped to Redis |
| `APP_PORT` | `8080` | Host port mapped to ModelMux in Compose |
| `GEMINI_API_KEY` | *(blank)* | Optional Gemini API key |
| `GROQ_API_KEY` | *(blank)* | Optional Groq API key |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Local Ollama endpoint |

## Standalone Docker Build & Run (Day 51)
```powershell
docker build -t modelmux:latest .
docker run -d --name modelmux -p 8000:8000 -e CONFIG_PATH=config.mock.yaml -e ADMIN_SECRET=change-me-in-production modelmux:latest
docker exec modelmux whoami   # outputs: appuser
docker inspect --format "{{.State.Health.Status}}" modelmux
docker stop modelmux; docker rm modelmux
```

## Local Development & Tests
Run the full suite (SQLite default):
```powershell
.\venv\Scripts\python.exe -m pytest
```

Run PostgreSQL integration checks against a running PostgreSQL instance:
```powershell
$env:TEST_DATABASE_URL="postgresql+psycopg://modelmux:<PASSWORD>@127.0.0.1:5432/modelmux"
.\venv\Scripts\python.exe -m pytest tests/test_db_postgres_compat.py -v
Remove-Item Env:TEST_DATABASE_URL
```

## Load Testing Setup (Day 54)
Locust is kept as a dev-only dependency in [requirements-dev.txt](requirements-dev.txt) so it is not installed in the production Docker image.

### 1. Install dev dependency
```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

### 2. Start ModelMux in mock-only mode
Either use Docker Compose (port `8080`, defaults to `CONFIG_PATH=config.mock.yaml`):
```powershell
docker compose up -d
```
Or run Uvicorn locally (port `8000`):
```powershell
$env:CONFIG_PATH = "config.mock.yaml"
.\venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```

### 3. Create a high-rate-limit key (avoids HTTP 429 distortion)
The default Day 53 `demo-key` is capped at `60 req/min`, which throttles 10 concurrent users sending a request every 1–2s. Seed a dedicated load-test key with a higher limit:
```powershell
# Docker Compose
docker compose exec app python scripts/seed_demo.py --name loadtest-key --tenant loadtest --rate-limit 10000

# Local Uvicorn
.\venv\Scripts\python.exe scripts/seed_demo.py --name loadtest-key --tenant loadtest --rate-limit 10000
```

### 4. Run Locust (Web UI or headless)
Export the printed key via `MODELMUX_API_KEY` (never hardcode it in [loadtests/locustfile.py](loadtests/locustfile.py)):
```powershell
$env:MODELMUX_API_KEY = "<YOUR_LOADTEST_API_KEY>"

# Web UI (open http://127.0.0.1:8089, set 10 users, spawn rate 2)
.\venv\Scripts\locust.exe -f loadtests/locustfile.py --host http://127.0.0.1:8080

# Headless 10-user smoke test (use http://127.0.0.1:8000 for local Uvicorn)
.\venv\Scripts\locust.exe -f loadtests/locustfile.py --host http://127.0.0.1:8080 --headless -u 10 -r 2 -t 30s --only-summary
```

The scenario sends `temperature: 0.7` with unique `X-Request-Id` headers to bypass exact-match Redis caching, asserts `provider == "mock"` so external LLM quotas are never touched, and reports any HTTP `429` or unexpected `cache_hit: true` as a failure.
