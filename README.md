# ModelMux

An async, multi-provider LLM gateway (Mock, Ollama, Gemini, Groq) built with FastAPI, SQLAlchemy, Redis, and Chart.js.

## Docker Build & Run (Day 51)

### Build the image
```powershell
docker build -t modelmux:latest .
```

### Run standalone (mock-only / degraded mode without Redis)
Pass environment variables at runtime instead of baking secrets into the image:
```powershell
docker run -d --name modelmux -p 8000:8000 `
  -e ADMIN_SECRET=change-me-in-production `
  modelmux:latest
```

Or pass an env file (never commit `.env`):
```powershell
docker run -d --name modelmux -p 8000:8000 --env-file .env modelmux:latest
```

### Run with host Redis
```powershell
docker compose up -d redis
docker run -d --name modelmux -p 8000:8000 `
  -e ADMIN_SECRET=change-me-in-production `
  -e REDIS_URL=redis://host.docker.internal:6379/0 `
  modelmux:latest
```

### Verify running container
- Health check: `http://127.0.0.1:8000/health`
- Swagger docs: `http://127.0.0.1:8000/docs`
- Dashboard: `http://127.0.0.1:8000/dashboard`
- Inspect non-root user: `docker exec modelmux whoami` (outputs `appuser`)
- Inspect health status: `docker inspect --format "{{.State.Health.Status}}" modelmux`

### Stop and clean up
```powershell
docker stop modelmux
docker rm modelmux
```

## Local Tests
```powershell
.\venv\Scripts\python.exe -m pytest
```
