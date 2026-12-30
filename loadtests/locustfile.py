r"""
ModelMux Locust load-test scenario (Day 54).

Simulates concurrent users sending authenticated POST /v1/chat requests against
the Mock provider (`config.mock.yaml`) to measure throughput (RPS), latency
percentiles, and error rates without consuming external LLM quotas or costs.

Usage:
    $env:MODELMUX_API_KEY = "<your-high-rate-limit-key>"
    .\venv\Scripts\locust.exe -f loadtests/locustfile.py --host http://127.0.0.1:8080

Design choices:
- Never hardcodes API keys; reads MODELMUX_API_KEY from the environment.
- Uses temperature=0.7 (> 0) and unique X-Request-Id headers so Redis exact-match
  caching is bypassed and never distorts latency or throughput measurements.
- Fails requests with HTTP 429 so rate-limit throttling is visible immediately
  (seed a high-limit key with `scripts/seed_demo.py --rate-limit 10000` for
  unthrottled load measurements).
- Asserts `provider == "mock"` on every response so misconfigured gateways do
  not silently burn real provider quotas.
"""

import os
import random
import uuid

from locust import HttpUser, between, events, task

PROMPTS = (
    "Summarize the role of a reverse proxy in three sentences.",
    "Explain why exponential backoff with jitter helps during transient outages.",
    "List four common HTTP status codes used by REST APIs and when to return each.",
    "Compare SQLite and PostgreSQL for a multi-worker web service.",
    "Describe how a token bucket rate limiter controls request bursts.",
    "What is the difference between p50, p95, and p99 request latency?",
)


def _load_api_key() -> str:
    """Read MODELMUX_API_KEY from the environment; fail loudly if absent."""
    api_key = os.getenv("MODELMUX_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "MODELMUX_API_KEY is not set. Seed a high-limit key with "
            "`python scripts/seed_demo.py --name loadtest-key --tenant loadtest --rate-limit 10000` "
            "and export it via `$env:MODELMUX_API_KEY = 'mm_...'` before running Locust."
        )
    return api_key


@events.test_start.add_listener
def _validate_environment(environment, **kwargs) -> None:
    try:
        _load_api_key()
    except RuntimeError as exc:
        print(f"[ModelMux Locust] ERROR: {exc}")
        environment.process_exit_code = 1
        if environment.runner is not None:
            environment.runner.quit()


class ModelMuxUser(HttpUser):
    """Simulates a client sending uncached Mock chat requests to POST /v1/chat."""

    wait_time = between(1.0, 2.0)

    def on_start(self) -> None:
        self.api_key = _load_api_key()
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    @task
    def chat(self) -> None:
        prompt = random.choice(PROMPTS)
        request_headers = {
            **self.headers,
            "X-Request-Id": f"locust-{uuid.uuid4().hex[:12]}",
        }
        payload = {
            "messages": [{"role": "user", "content": prompt}],
            # temperature > 0 bypasses exact-match response caching
            "temperature": 0.7,
            "max_tokens": 128,
        }

        with self.client.post(
            "/v1/chat",
            json=payload,
            headers=request_headers,
            name="/v1/chat",
            catch_response=True,
        ) as resp:
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "?")
                resp.failure(
                    f"HTTP 429 rate limited (Retry-After={retry_after}s); "
                    "use a high-limit API key for undistorted measurements"
                )
                return

            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}")
                return

            try:
                body = resp.json()
            except ValueError:
                resp.failure("Invalid JSON response")
                return

            provider = body.get("provider")
            if provider != "mock":
                resp.failure(
                    f"Expected provider='mock' but got {provider!r}; "
                    "start ModelMux with CONFIG_PATH=config.mock.yaml"
                )
                return

            if body.get("cache_hit") is True:
                resp.failure("Unexpected cache_hit=true on uncached load-test request")
                return

            resp.success()
