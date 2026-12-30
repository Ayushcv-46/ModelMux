"""
Day 52 — PostgreSQL Compatibility & URL Redaction Tests

Verifies:
1. normalize_database_url maps postgres:// and postgresql:// to postgresql+psycopg:// while preserving SQLite.
2. create_db_engine passes check_same_thread=False only for SQLite and pool_pre_ping=True for PostgreSQL.
3. redact_url_password scrubs passwords from DATABASE_URL and REDIS_URL before logging.
4. init_db uses PostgreSQL-valid DEFAULT FALSE (not DEFAULT 0) for boolean migration columns.
5. Optional live PostgreSQL integration test runs when TEST_DATABASE_URL is configured.
"""

import os
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.auth import create_api_key, verify_api_key
from app.db import ApiKey, RequestLog, create_db_engine, init_db, normalize_database_url
from app.reliability.sanitizer import redact_url_password
from app.stats import (
    get_key_stats,
    get_provider_stats,
    get_recent_fallback_events,
    get_request_timeseries,
    get_request_totals,
)


def test_normalize_database_url():
    assert normalize_database_url("sqlite:///./modelmux.db") == "sqlite:///./modelmux.db"
    assert normalize_database_url("postgres://u:p@db:5432/modelmux") == "postgresql+psycopg://u:p@db:5432/modelmux"
    assert normalize_database_url("postgresql://u:p@db:5432/modelmux") == "postgresql+psycopg://u:p@db:5432/modelmux"
    assert (
        normalize_database_url("postgresql+psycopg://u:p@db:5432/modelmux")
        == "postgresql+psycopg://u:p@db:5432/modelmux"
    )


def test_create_db_engine_uses_dialect_appropriate_options():
    with patch("app.db.create_engine") as mock_create:
        create_db_engine("sqlite:///./test.db")
        mock_create.assert_called_once_with(
            "sqlite:///./test.db",
            connect_args={"check_same_thread": False},
        )

    with patch("app.db.create_engine") as mock_create:
        create_db_engine("postgresql+psycopg://user:pass@postgres:5432/modelmux")
        mock_create.assert_called_once_with(
            "postgresql+psycopg://user:pass@postgres:5432/modelmux",
            pool_pre_ping=True,
        )


def test_redact_url_password_masks_secrets():
    pg_url = "postgresql+psycopg://modelmux:super_secret_pw@postgres:5432/modelmux"
    redacted_pg = redact_url_password(pg_url)
    assert "super_secret_pw" not in redacted_pg
    assert redacted_pg == "postgresql+psycopg://modelmux:[REDACTED]@postgres:5432/modelmux"

    redis_url = "redis://:redis_secret@redis:6379/0"
    redacted_redis = redact_url_password(redis_url)
    assert "redis_secret" not in redacted_redis
    assert redacted_redis == "redis://:[REDACTED]@redis:6379/0"

    plain_redis = "redis://redis:6379/0"
    assert redact_url_password(plain_redis) == plain_redis


def test_init_db_uses_boolean_false_default_for_postgresql():
    executed_sql: list[str] = []

    mock_conn = MagicMock()
    mock_conn.execute.side_effect = lambda stmt: executed_sql.append(str(stmt))
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.__exit__.return_value = False

    mock_engine = MagicMock()
    mock_engine.dialect.name = "postgresql"
    mock_engine.connect.return_value = mock_conn

    mock_inspector = MagicMock()
    mock_inspector.get_table_names.return_value = ["requests", "api_keys"]
    mock_inspector.get_columns.side_effect = lambda tbl: [{"name": "id"}]

    with (
        patch("app.db.Base.metadata.create_all"),
        patch("app.db.inspect", return_value=mock_inspector),
    ):
        init_db(target_engine=mock_engine)

    cache_hit_stmts = [s for s in executed_sql if "cache_hit" in s]
    assert len(cache_hit_stmts) == 1
    assert "DEFAULT FALSE" in cache_hit_stmts[0]
    assert "DEFAULT 0" not in cache_hit_stmts[0]


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="Set TEST_DATABASE_URL to run live PostgreSQL integration test.",
)
def test_live_postgresql_roundtrip_and_stats():
    """Verify models, auth, logging, stats, and fallback queries against live PostgreSQL."""
    pg_url = normalize_database_url(os.environ["TEST_DATABASE_URL"])
    pg_engine = create_db_engine(pg_url)
    assert pg_engine.dialect.name == "postgresql"

    init_db(target_engine=pg_engine)
    PgSession = sessionmaker(autocommit=False, autoflush=False, bind=pg_engine)
    db = PgSession()
    try:
        # Verify connectivity
        assert db.execute(text("SELECT 1")).scalar() == 1

        # Clean any prior test tenant records
        db.query(RequestLog).filter(RequestLog.tenant_id == "pg-smoke-tenant").delete()
        db.query(ApiKey).filter(ApiKey.tenant_id == "pg-smoke-tenant").delete()
        db.commit()

        key_rec, plain_key = create_api_key(
            db,
            name="pg-smoke-key",
            rate_limit=20,
            tenant_id="pg-smoke-tenant",
        )
        assert verify_api_key(db, plain_key) is not None

        now = datetime.now(UTC)
        db.add_all(
            [
                RequestLog(
                    request_id="pg_req_1",
                    tenant_id="pg-smoke-tenant",
                    api_key_id=key_rec.id,
                    created_at=now,
                    provider="mock_b",
                    model="mock-1",
                    status="success",
                    latency_ms=40,
                    tokens_in=4,
                    tokens_out=5,
                    cache_hit=False,
                    cost_usd=0.00001,
                    usage_source="estimated",
                    attempts=[
                        {"attempt": 1, "provider": "mock_a", "status": 502, "duration_ms": 5, "error": "fail"},
                        {"attempt": 2, "provider": "mock_b", "status": 200, "duration_ms": 35, "error": None},
                    ],
                ),
                RequestLog(
                    request_id="pg_req_2",
                    tenant_id="pg-smoke-tenant",
                    api_key_id=key_rec.id,
                    created_at=now,
                    provider="mock_b",
                    model="mock-1",
                    status="success",
                    latency_ms=2,
                    tokens_in=4,
                    tokens_out=5,
                    cache_hit=True,
                    cost_usd=0.0,
                    usage_source="cache",
                    attempts=[],
                ),
            ]
        )
        db.commit()

        totals = get_request_totals(db, tenant_id="pg-smoke-tenant")
        assert totals.total_requests == 2
        assert totals.cache_hits == 1
        assert totals.total_cost_usd == pytest.approx(0.00001)

        prov_stats = get_provider_stats(db, tenant_id="pg-smoke-tenant")
        assert len(prov_stats) == 1
        assert prov_stats[0].provider == "mock_b"

        key_stats = get_key_stats(db, tenant_id="pg-smoke-tenant")
        assert len(key_stats) == 1
        assert key_stats[0].requests == 2

        ts = get_request_timeseries(db, bucket="hour", tenant_id="pg-smoke-tenant")
        assert len(ts) == 1
        assert ts[0].requests == 2

        fallbacks = get_recent_fallback_events(db, limit=20, tenant_id="pg-smoke-tenant")
        assert len(fallbacks) == 1
        assert fallbacks[0].from_provider == "mock_a"
        assert fallbacks[0].to_provider == "mock_b"

        # Cleanup test rows
        db.query(RequestLog).filter(RequestLog.tenant_id == "pg-smoke-tenant").delete()
        db.query(ApiKey).filter(ApiKey.tenant_id == "pg-smoke-tenant").delete()
        db.commit()
    finally:
        db.close()
        pg_engine.dispose()
