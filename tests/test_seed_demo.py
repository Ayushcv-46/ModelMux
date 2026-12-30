"""
Day 53 — Demo Seed Script & Mock-Only Quickstart Tests

Verifies:
1. seed_demo_api_key creates an active demo key and stores only its SHA-256 hash.
2. Re-running seed_demo_api_key is idempotent (same row returned, plain_key=None, no duplicates).
3. The generated demo key authenticates cleanly via verify_api_key.
4. config.mock.yaml loads cleanly with mock-only priority and pricing for mock-1.
5. load_yaml_config honors CONFIG_PATH env var when no explicit path is supplied.
"""

from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_api_key, verify_api_key
from app.config import load_yaml_config
from app.db import ApiKey, Base, init_db
from scripts.seed_demo import DEFAULT_DEMO_NAME, DEFAULT_DEMO_TENANT, seed_demo_api_key


def _make_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(target_engine=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, TestingSession()


def test_seed_demo_api_key_is_idempotent_and_hashes_key():
    engine, db = _make_db()
    try:
        # 1st run creates the demo key and returns plaintext once
        rec1, plain1 = seed_demo_api_key(db)
        assert plain1 is not None
        assert plain1.startswith("mm_")
        assert rec1.name == DEFAULT_DEMO_NAME
        assert rec1.tenant_id == DEFAULT_DEMO_TENANT
        assert rec1.active is True
        assert rec1.key_hash == hash_api_key(plain1)
        assert rec1.key_hash != plain1
        assert verify_api_key(db, plain1) is not None

        # 2nd run is an idempotent no-op: returns same record, no new plaintext, still 1 row
        rec2, plain2 = seed_demo_api_key(db)
        assert plain2 is None
        assert rec2.id == rec1.id
        assert rec2.key_hash == rec1.key_hash
        assert db.query(ApiKey).count() == 1
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_mock_quickstart_config_and_config_path_env(monkeypatch):
    cfg_path = Path("config.mock.yaml")
    assert cfg_path.is_file()

    monkeypatch.setenv("CONFIG_PATH", str(cfg_path))
    cfg = load_yaml_config()
    assert cfg.routing.priority == ["mock"]
    assert cfg.get_model_price("mock-1") is not None


def test_examples_and_readme_exist_with_no_real_secrets():
    examples = Path("docs/examples.md").read_text(encoding="utf-8")
    readme = Path("README.md").read_text(encoding="utf-8")

    assert "/health" in examples
    assert "/v1/chat" in examples
    assert "/v1/requests" in examples
    assert "/v1/stats/summary" in examples
    assert "scripts/seed_demo.py" in readme
    assert "docker compose up -d --build" in readme
    assert "docs/examples.md" in readme
    assert "AIza" not in examples and "gsk_" not in examples
    assert "AIza" not in readme and "gsk_" not in readme
