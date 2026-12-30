# ModelMux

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
