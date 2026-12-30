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

## OpenAI-compatible text chat

With the Mock quickstart running and the ModelMux tenant key set above, send a non-streaming completion from PowerShell.

```powershell
$body = @{
    model = "mock-1"
    messages = @(@{ role = "user"; content = "Hello ModelMux" })
    temperature = 0
    max_completion_tokens = 32
} | ConvertTo-Json -Depth 5
$reply = Invoke-RestMethod -Method Post -Uri "$BASE_URL/v1/chat/completions" `
    -Headers @{ Authorization = "Bearer $MODELMUX_KEY" } -ContentType "application/json" -Body $body
$reply | ConvertTo-Json -Depth 6
```

Each response has a fresh `chatcmpl-…` ID, `object: "chat.completion"`, a Unix timestamp in seconds, and the model reported by the successful adapter. With this prompt Mock returns `choices[0].message.content` equal to `This is a mock response.` and usage of 2 prompt tokens, 5 completion tokens and 7 total. Hosted adapters use their available token counters, with missing counts defaulting to zero.

For a standalone LangChain client, install `langchain-openai` in the client environment and set `MODELMUX_API_KEY` to a ModelMux tenant key.

```python
import os
from langchain_openai import ChatOpenAI

chat = ChatOpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key=os.environ["MODELMUX_API_KEY"],
    model="mock-1",
    temperature=0,
    max_tokens=32,
    streaming=False,
    use_responses_api=False,
)
print(chat.invoke("Hello ModelMux").content)
```

Use string content for every message. Request one choice (`n=1` or omit it). Supply at most one of `max_tokens` and `max_completion_tokens`. For Phase 2, remove `top_p` from the agent's client settings. Sending it, even as 1, produces HTTP 422. Tool binding, JSON-schema output, streaming and the Responses API are outside this endpoint's scope.

`finish_reason` is `stop` for Mock's completed canned reply. The real adapters map recognized provider reasons to `stop`, `length` (token limit), or `content_filter` (recognized filtering outcomes). An absent or unmapped reason, including on an older cache entry, is returned as JSON `null`. The gateway never infers truncation from token counts. If the upstream omits its model identifier, ModelMux uses the successful adapter's model name.

Errors have an `error` object with `message`, `type`, `param` and `code`. Check the HTTP status and, for local rate limits, the `Retry-After` and `X-RateLimit-Remaining` headers. If every upstream attempt fails, the gateway returns 503.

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
