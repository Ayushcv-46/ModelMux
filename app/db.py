import os
from collections.abc import Generator
from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.config import settings


def normalize_database_url(raw_url: str) -> str:
    """Normalize postgres:// or postgresql:// URLs to use psycopg v3 driver."""
    url = (raw_url or "").strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def create_db_engine(database_url: str | None = None):
    """Create a SQLAlchemy engine compatible with both SQLite and PostgreSQL."""
    url = normalize_database_url(database_url or os.getenv("DATABASE_URL") or settings.database_url)
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True)


DATABASE_URL = normalize_database_url(os.getenv("DATABASE_URL") or settings.database_url)

engine = create_db_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


class RequestLog(Base):
    __tablename__ = "requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, autoincrement=True)
    request_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    routing_decision: Mapped[str | None] = mapped_column(String(50), nullable=True)
    attempts: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True, default=list)
    tenant_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    api_key_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    usage_source: Mapped[str] = mapped_column(String(30), nullable=False, default="estimated")


class ApiKey(Base):
    """
    API Keys for ModelMux clients (Day 31).

    Stores ONLY the SHA-256 hash of the API key, never the plain key.
    Includes tenant identification and per-key rate limits.
    """

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    rate_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    throttled_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )


def init_db(target_engine=None) -> None:
    """Create all tables in the target database and ensure columns exist."""
    bind = target_engine or engine
    Base.metadata.create_all(bind=bind)

    with bind.connect() as conn:
        inspector = inspect(bind)
        bool_default = "FALSE" if bind.dialect.name == "postgresql" else "0"
        if "requests" in inspector.get_table_names():
            columns = [c["name"] for c in inspector.get_columns("requests")]
            if "request_id" not in columns:
                conn.execute(text("ALTER TABLE requests ADD COLUMN request_id VARCHAR(50)"))
            if "routing_decision" not in columns:
                conn.execute(text("ALTER TABLE requests ADD COLUMN routing_decision VARCHAR(50)"))
            if "attempts" not in columns:
                conn.execute(text("ALTER TABLE requests ADD COLUMN attempts JSON"))
            if "tenant_id" not in columns:
                conn.execute(text("ALTER TABLE requests ADD COLUMN tenant_id VARCHAR(50)"))
            if "cache_hit" not in columns:
                conn.execute(text(f"ALTER TABLE requests ADD COLUMN cache_hit BOOLEAN NOT NULL DEFAULT {bool_default}"))
            if "cost_usd" not in columns:
                conn.execute(text("ALTER TABLE requests ADD COLUMN cost_usd FLOAT NOT NULL DEFAULT 0.0"))
            if "usage_source" not in columns:
                conn.execute(
                    text("ALTER TABLE requests ADD COLUMN usage_source VARCHAR(30) NOT NULL DEFAULT 'estimated'")
                )
            if "api_key_id" not in columns:
                conn.execute(text("ALTER TABLE requests ADD COLUMN api_key_id INTEGER"))
            conn.commit()
        if "api_keys" in inspector.get_table_names():
            key_columns = [c["name"] for c in inspector.get_columns("api_keys")]
            if "throttled_count" not in key_columns:
                conn.execute(text("ALTER TABLE api_keys ADD COLUMN throttled_count INTEGER NOT NULL DEFAULT 0"))
            conn.commit()


def get_db() -> Generator[Session]:
    """FastAPI dependency for yielding database sessions."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Auto-initialize SQLite immediately on import; PostgreSQL initializes in FastAPI lifespan
if DATABASE_URL.startswith("sqlite"):
    init_db()
