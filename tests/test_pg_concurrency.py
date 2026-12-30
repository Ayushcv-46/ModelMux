"""
Day 56 — PostgreSQL Concurrency Regression Test.

Verifies that ModelMux does NOT hold SQLAlchemy database connections open across
async provider awaits and does NOT exhaust/deadlock a constrained QueuePool
(`pool_size=5, max_overflow=10` = 15 connections, matching SQLAlchemy defaults)
under 40 concurrent authenticated POST /v1/chat requests.

Runs against an isolated temporary PostgreSQL database (created and dropped by
the test) so existing application tables and records are never modified.
Skipped automatically when TEST_DATABASE_URL is not set.
"""

import asyncio
import os
import uuid

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.auth import create_api_key, get_current_api_key
from app.db import RequestLog, get_db, init_db, normalize_database_url
from app.main import app, get_provider, get_rate_limiter, get_response_cache, get_router
from app.providers.mock import MockProvider
from app.ratelimit import InMemoryRateLimiter
from app.routing.router import Router

CONCURRENT_REQUESTS = 40
POOL_SIZE = 5
MAX_OVERFLOW = 10
POOL_TIMEOUT_SECONDS = 5.0
MOCK_DELAY_SECONDS = 0.25


def _create_isolated_database(base_pg_url: str) -> tuple[str, str, str]:
    """Create a fresh temporary PostgreSQL database; returns (admin_url, test_url, db_name)."""
    parsed = make_url(base_pg_url)
    db_name = f"modelmux_conc_test_{uuid.uuid4().hex[:10]}"
    admin_url = parsed.set(database="postgres").render_as_string(hide_password=False)
    test_url = parsed.set(database=db_name).render_as_string(hide_password=False)

    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    finally:
        admin_engine.dispose()

    return admin_url, test_url, db_name


def _drop_isolated_database(admin_url: str, db_name: str) -> None:
    """Terminate lingering connections and drop the temporary test database."""
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    try:
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db_name AND pid <> pg_backend_pid()"
                ),
                {"db_name": db_name},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
    finally:
        admin_engine.dispose()


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="Set TEST_DATABASE_URL to run live PostgreSQL concurrency regression test.",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/chat", "/v1/chat/completions"])
async def test_postgresql_concurrent_chat_releases_connections(path, monkeypatch):
    """
    40 concurrent authenticated POST /v1/chat requests with a 0.25s Mock provider
    must succeed on a 15-connection QueuePool without timeouts, deadlocks, missing
    logs, or leaked/idle-in-transaction PostgreSQL connections.
    """
    monkeypatch.setenv("CONFIG_PATH", "config.mock.yaml")
    base_url = normalize_database_url(os.environ["TEST_DATABASE_URL"])
    admin_url, test_url, db_name = _create_isolated_database(base_url)

    pg_engine = create_engine(
        test_url,
        pool_pre_ping=True,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_SECONDS,
    )
    saved_overrides = dict(app.dependency_overrides)

    try:
        init_db(target_engine=pg_engine)
        TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=pg_engine)

        seed_db = TestSessionLocal()
        try:
            key_rec, plain_key = create_api_key(
                seed_db,
                name="pg-conc-key",
                rate_limit=10_000,
                tenant_id="pg-conc-tenant",
            )
            key_id = key_rec.id
        finally:
            seed_db.close()

        def override_get_db():
            db = TestSessionLocal()
            try:
                yield db
            finally:
                db.close()

        in_mem_limiter = InMemoryRateLimiter()
        slow_mock = MockProvider(min_delay=MOCK_DELAY_SECONDS, max_delay=MOCK_DELAY_SECONDS)

        # Exercise real get_current_api_key against the isolated PostgreSQL DB
        app.dependency_overrides.pop(get_current_api_key, None)
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_provider] = lambda: slow_mock
        app.dependency_overrides[get_router] = lambda: Router({"mock": slow_mock})
        app.dependency_overrides[get_rate_limiter] = lambda: in_mem_limiter
        app.dependency_overrides[get_response_cache] = lambda: None

        request_ids = [f"pgconc_{i:03d}" for i in range(CONCURRENT_REQUESTS)]
        headers_base = {
            "Authorization": f"Bearer {plain_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": "mock-1",
            "messages": [{"role": "user", "content": "Concurrency regression test"}],
            "temperature": 0.7,
            "max_tokens": 32,
        }

        async def send_one(client: httpx.AsyncClient, req_id: str) -> httpx.Response:
            return await client.post(
                path,
                json=payload,
                headers={**headers_base, "X-Request-Id": req_id},
            )

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            responses = await asyncio.wait_for(
                asyncio.gather(*(send_one(client, rid) for rid in request_ids)),
                timeout=15.0,
            )

        assert len(responses) == CONCURRENT_REQUESTS
        for resp in responses:
            assert resp.status_code == 200, f"Unexpected {resp.status_code}: {resp.text}"
            body = resp.json()
            if path == "/v1/chat":
                assert body["provider"] == "mock"
                assert body["cache_hit"] is False
            else:
                assert body["object"] == "chat.completion"
                assert body["model"] == "mock-1"

        # Pool must have zero leaked checked-out connections after requests finish
        assert pg_engine.pool.checkedout() == 0

        # Verify request logs persisted accurately and no idle-in-transaction connections remain
        verify_db = TestSessionLocal()
        try:
            logs = verify_db.query(RequestLog).filter(RequestLog.tenant_id == "pg-conc-tenant").all()
            assert len(logs) == CONCURRENT_REQUESTS
            assert {row.request_id for row in logs} == set(request_ids)
            assert all(row.status == "success" for row in logs)
            assert all(row.api_key_id == key_id for row in logs)
            assert all(row.provider == "mock" for row in logs)
            assert all(row.cache_hit is False for row in logs)

            idle_in_tx = verify_db.execute(
                text(
                    "SELECT COUNT(*) FROM pg_stat_activity WHERE datname = :db_name AND state = 'idle in transaction'"
                ),
                {"db_name": db_name},
            ).scalar()
            assert idle_in_tx == 0
        finally:
            verify_db.close()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)
        pg_engine.dispose()
        _drop_isolated_database(admin_url, db_name)
