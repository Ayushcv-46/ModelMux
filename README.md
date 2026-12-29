# ModelMux

An async, multi-provider LLM gateway (Mock, Ollama, Gemini, Groq) built with FastAPI, SQLAlchemy, Redis, PostgreSQL, and Chart.js.

## Docker Compose Stack (App + PostgreSQL + Redis — Day 52)

### 1. Configure environment variables
Copy `.env.example` to `.env` and set strong values for `ADMIN_SECRET` and `POSTGRES_PASSWORD` (never commit `.env`):
```powershell
Copy-Item .env.example .env
```

### 2. Start all three services
```powershell
docker compose up -d --build
```
Docker Compose starts `postgres` and `redis` first, waits until both pass their health checks, and then starts `app` (`modelmux-app`) using service-name networking (`postgres:5432`, `redis:6379`).

### 3. Verify services and health
```powershell
docker compose ps
Invoke-RestMethod http://127.0.0.1:8000/health
```
- Health check: `http://127.0.0.1:8000/health` (expects `{"status":"ok","redis":"up"}`)
- Swagger docs: `http://127.0.0.1:8000/docs`
- Dashboard: `http://127.0.0.1:8000/dashboard`

### 4. Safe shutdown (preserves PostgreSQL and Redis volumes)
```powershell
docker compose down
```
> Only use `docker compose down -v` if you intentionally want to **delete** persisted PostgreSQL and Redis data.

### Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./modelmux.db` | SQLAlchemy URL (`sqlite:///...` or `postgresql+psycopg://...`) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis URL for rate limiting and response caching |
| `ADMIN_SECRET` | `modelmux-admin-secret-dev` | Secret for `/admin/*` and global stats access |
| `POSTGRES_USER` | `modelmux` | PostgreSQL user for Compose |
| `POSTGRES_PASSWORD` | `modelmux_dev_password` | PostgreSQL password for Compose (override in `.env`) |
| `POSTGRES_DB` | `modelmux` | PostgreSQL database name for Compose |
| `POSTGRES_PORT` | `5432` | Host port mapped to PostgreSQL |
| `REDIS_PORT` | `6379` | Host port mapped to Redis |
| `APP_PORT` | `8000` | Host port mapped to ModelMux |
| `GEMINI_API_KEY` | *(blank)* | Optional Gemini API key |
| `GROQ_API_KEY` | *(blank)* | Optional Groq API key |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Local Ollama endpoint |

## Standalone Docker Build & Run (Day 51)
```powershell
docker build -t modelmux:latest .
docker run -d --name modelmux -p 8000:8000 -e ADMIN_SECRET=change-me-in-production modelmux:latest
docker exec modelmux whoami   # outputs: appuser
docker inspect --format "{{.State.Health.Status}}" modelmux
docker stop modelmux; docker rm modelmux
```

## Local Tests
Run the full suite (SQLite default):
```powershell
.\venv\Scripts\python.exe -m pytest
```

Run PostgreSQL integration checks against a running PostgreSQL instance:
```powershell
$env:TEST_DATABASE_URL="postgresql+psycopg://modelmux:modelmux_dev_password@127.0.0.1:5432/modelmux"
.\venv\Scripts\python.exe -m pytest tests/test_db_postgres_compat.py -v
Remove-Item Env:TEST_DATABASE_URL
```
