# syntax=docker/dockerfile:1
FROM python:3.13-slim

# Disable .pyc writes, flush logs immediately, and avoid pip cache bloat
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Create a non-root system user and group
RUN addgroup --system appgroup && adduser --system --ingroup appgroup appuser

# Install dependencies before copying source code to maximize Docker layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy runtime application files (secrets, venv, git, and local DBs excluded via .dockerignore)
COPY --chown=appuser:appgroup app ./app
COPY --chown=appuser:appgroup static ./static
COPY --chown=appuser:appgroup scripts ./scripts
COPY --chown=appuser:appgroup config.yaml ./config.yaml
COPY --chown=appuser:appgroup config.mock.yaml ./config.mock.yaml

# Ensure appuser can create and write SQLite modelmux.db inside /app
RUN chown appuser:appgroup /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); assert r.status == 200"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
