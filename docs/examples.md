# ModelMux Sample API Calls (Day 53)

All examples below target the default Docker Compose quickstart URL (`http://127.0.0.1:8080`).  
If you run Uvicorn locally on port `8000`, replace `8080` with `8000`.

> **Windows PowerShell tip:** PowerShell aliases `curl` to `Invoke-WebRequest`. Run `curl.exe` instead of `curl` when pasting these commands verbatim in PowerShell.

Set placeholders first:
```bash
export BASE_URL="http://127.0.0.1:8080"
export MODELMUX_KEY="<YOUR_DEMO_API_KEY>"
export ADMIN_SECRET="<YOUR_ADMIN_SECRET>"
```

On PowerShell:
```powershell
$BASE_URL = "http://127.0.0.1:8080"
$MODELMUX_KEY = "<YOUR_DEMO_API_KEY>"
$ADMIN_SECRET = "<YOUR_ADMIN_SECRET>"
```

---

## 1. Health Check
```bash
curl -s http://127.0.0.1:8080/health
```
Expected (with Redis running):
```json
{"status":"ok","redis":"up"}
```

---

## 2. Authentication Failure (Expected `401 Unauthorized`)
```bash
curl -i -X POST http://127.0.0.1:8080/v1/chat \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Hello without a key"}]}'
```

---

## 3. Authenticated Chat Request (Mock Provider — Zero External Keys)
```bash
curl -i -X POST http://127.0.0.1:8080/v1/chat \
  -H "Authorization: Bearer $MODELMUX_KEY" \
  -H "Content-Type: application/json" \
  -H "X-Request-Id: req_demo_001" \
  -d '{
    "messages": [{"role": "user", "content": "Hello ModelMux!"}],
    "temperature": 0.5
  }'
```
Look for `X-RateLimit-Remaining` in the response headers and `"provider": "mock"`, `"cache_hit": false` in the JSON body.

---

## 4. Deterministic Cache Hit (`temperature: 0`)
Send the exact same request **twice**. The first call misses (`"cache_hit": false`) and stores the reply in Redis; the second returns in milliseconds with `"cache_hit": true` and `$0.00` cost logged:
```bash
curl -s -X POST http://127.0.0.1:8080/v1/chat \
  -H "Authorization: Bearer $MODELMUX_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [{"role": "user", "content": "What is a token bucket?"}],
    "temperature": 0
  }'
```

---

## 5. Request History & Request ID Filter
```bash
curl -s "http://127.0.0.1:8080/v1/requests?limit=10" \
  -H "Authorization: Bearer $MODELMUX_KEY"

curl -s "http://127.0.0.1:8080/v1/requests?request_id=req_demo_001" \
  -H "Authorization: Bearer $MODELMUX_KEY"
```

---

## 6. Stats & Observability Endpoints

### Summary (top dashboard cards)
```bash
curl -s "http://127.0.0.1:8080/v1/stats/summary" \
  -H "Authorization: Bearer $MODELMUX_KEY"
```

### Provider breakdown (`requests`, `error_rate`, `p50_ms`, `p95_ms`, `p99_ms`, `cost_usd`)
```bash
curl -s "http://127.0.0.1:8080/v1/stats/providers" \
  -H "Authorization: Bearer $MODELMUX_KEY"
```

### API key usage & throttled count (owner-scoped; use `X-Admin-Secret` for global view)
```bash
curl -s "http://127.0.0.1:8080/v1/stats/keys" \
  -H "Authorization: Bearer $MODELMUX_KEY"
```

### Time-series (`bucket=hour` or `bucket=minute`)
```bash
curl -s "http://127.0.0.1:8080/v1/stats/timeseries?bucket=hour" \
  -H "Authorization: Bearer $MODELMUX_KEY"
```

### Circuit breaker states & last 20 fallback events
```bash
curl -s "http://127.0.0.1:8080/v1/stats/breakers?limit=20" \
  -H "Authorization: Bearer $MODELMUX_KEY"
```

---

## 7. Admin Endpoints (Requires `ADMIN_SECRET`)

### Create a new API key (e.g., low limit to test HTTP `429`)
```bash
curl -s -X POST http://127.0.0.1:8080/admin/keys \
  -H "X-Admin-Secret: $ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"name":"throttle-demo","rate_limit":2,"tenant_id":"demo-throttle"}'
```

Calling `/v1/chat` 3 times with that key triggers **HTTP 429 Too Many Requests** with `Retry-After` and `X-RateLimit-Remaining: 0`.

### Revoke an API key
```bash
curl -s -X POST http://127.0.0.1:8080/admin/keys/revoke \
  -H "X-Admin-Secret: $ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"key_id": 2}'
```
