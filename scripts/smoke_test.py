"""
Automated API smoke test for ModelMux (Day 57).

Verifies a running ModelMux instance configured with the Mock provider
(`CONFIG_PATH=config.mock.yaml`) without requiring external LLM credentials:
1. GET /health responds with HTTP 200 and status/redis fields.
2. Unauthenticated POST /v1/chat is rejected with HTTP 401.
3. Authenticated POST /v1/chat (using MODELMUX_API_KEY from env) responds with
   HTTP 200, provider == "mock", cache_hit == False, non-empty text, and an
   X-RateLimit-Remaining header.

Usage:
    $env:MODELMUX_API_KEY = "<your-api-key>"
    python scripts/smoke_test.py --base-url http://127.0.0.1:8000
"""

import argparse
import os
import sys

import httpx


def run_smoke_test(base_url: str, api_key: str, timeout: float = 10.0, require_redis: bool = False) -> None:
    """Execute smoke assertions against a live ModelMux base URL."""
    url = base_url.rstrip("/")
    with httpx.Client(base_url=url, timeout=timeout) as client:
        # 1. Health endpoint
        health_resp = client.get("/health")
        assert health_resp.status_code == 200, f"GET /health failed: {health_resp.status_code} {health_resp.text}"
        health_body = health_resp.json()
        if require_redis:
            assert health_body.get("status") == "ok", f"Expected healthy status='ok': {health_body}"
            assert health_body.get("redis") == "up", f"Expected redis='up': {health_body}"
        else:
            assert health_body.get("status") in {"ok", "degraded"}, f"Unexpected /health status: {health_body}"
            assert health_body.get("redis") in {"up", "down"}, f"Unexpected /health redis field: {health_body}"
        print(f"[smoke] PASS GET /health -> 200 (status={health_body['status']}, redis={health_body['redis']})")

        # 2. Unauthenticated request must be rejected
        unauth_resp = client.post(
            "/v1/chat",
            json={"messages": [{"role": "user", "content": "smoke unauth check"}]},
        )
        assert unauth_resp.status_code == 401, (
            f"Expected 401 without API key, got {unauth_resp.status_code}: {unauth_resp.text}"
        )
        print("[smoke] PASS POST /v1/chat (no key) -> 401")

        # 3. Authenticated Mock chat request
        chat_resp = client.post(
            "/v1/chat",
            headers={
                "Authorization": f"Bearer {api_key}",
                "X-Request-Id": "ci_smoke_001",
            },
            json={
                "messages": [{"role": "user", "content": "Hello ModelMux smoke test!"}],
                "temperature": 0.7,
                "max_tokens": 64,
            },
        )
        assert chat_resp.status_code == 200, f"POST /v1/chat failed: {chat_resp.status_code} {chat_resp.text}"
        chat_body = chat_resp.json()
        assert chat_body.get("provider") == "mock", f"Expected provider='mock', got {chat_body.get('provider')!r}"
        assert chat_body.get("cache_hit") is False, f"Expected cache_hit=False, got {chat_body.get('cache_hit')!r}"
        assert isinstance(chat_body.get("text"), str) and chat_body["text"].strip(), "Empty response text"
        assert "x-ratelimit-remaining" in {k.lower() for k in chat_resp.headers}, "Missing X-RateLimit-Remaining header"
        print(
            f"[smoke] PASS POST /v1/chat (mock) -> 200 "
            f"(provider={chat_body['provider']}, cache_hit={chat_body['cache_hit']}, "
            f"remaining={chat_resp.headers.get('X-RateLimit-Remaining')})"
        )

        # 4. When Redis is required, verify exact-match response caching (miss -> hit)
        if require_redis:
            cache_payload = {
                "messages": [{"role": "user", "content": "ModelMux CI cache smoke check"}],
                "temperature": 0.0,
                "max_tokens": 32,
            }
            auth_headers = {"Authorization": f"Bearer {api_key}"}
            miss_resp = client.post(
                "/v1/chat",
                headers={**auth_headers, "X-Request-Id": "ci_smoke_cache_miss"},
                json=cache_payload,
            )
            assert miss_resp.status_code == 200, f"Cache miss call failed: {miss_resp.status_code} {miss_resp.text}"
            assert miss_resp.json().get("cache_hit") is False, "Expected cache_hit=False on first temp=0 call"

            hit_resp = client.post(
                "/v1/chat",
                headers={**auth_headers, "X-Request-Id": "ci_smoke_cache_hit"},
                json=cache_payload,
            )
            assert hit_resp.status_code == 200, f"Cache hit call failed: {hit_resp.status_code} {hit_resp.text}"
            assert hit_resp.json().get("cache_hit") is True, "Expected cache_hit=True on second temp=0 call"
            print("[smoke] PASS Redis cache round-trip (miss -> hit)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run ModelMux API smoke checks")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Running ModelMux base URL")
    parser.add_argument(
        "--require-redis",
        action="store_true",
        help="Require /health redis='up' and verify a live Redis cache miss -> hit round-trip",
    )
    args = parser.parse_args()

    api_key = os.getenv("MODELMUX_API_KEY", "").strip()
    if not api_key:
        print("[smoke] ERROR: MODELMUX_API_KEY environment variable is required.", file=sys.stderr)
        sys.exit(1)

    run_smoke_test(base_url=args.base_url, api_key=api_key, require_redis=args.require_redis)


if __name__ == "__main__":
    main()
