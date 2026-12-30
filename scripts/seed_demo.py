"""
Idempotent seed script to create a demo ModelMux API key (Day 53).

Reuses the existing `app.auth.create_api_key` logic (cryptographically random key,
SHA-256 hash stored in PostgreSQL or SQLite). Safe to run repeatedly: if the demo
key already exists, it prints the existing record metadata and exits without
creating duplicates or rotating the key.

Usage:
    python scripts/seed_demo.py
    python scripts/seed_demo.py --name demo-key --tenant demo --rate-limit 60
"""

import argparse
import sys
from pathlib import Path

from sqlalchemy.orm import Session

# Add project root to sys.path so imports work cleanly from any working directory
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from app.auth import create_api_key
from app.db import DATABASE_URL, ApiKey, SessionLocal, init_db
from app.reliability.sanitizer import redact_url_password

DEFAULT_DEMO_NAME = "demo-key"
DEFAULT_DEMO_TENANT = "demo"
DEFAULT_DEMO_RATE_LIMIT = 60


def seed_demo_api_key(
    db: Session,
    name: str = DEFAULT_DEMO_NAME,
    rate_limit: int = DEFAULT_DEMO_RATE_LIMIT,
    tenant_id: str = DEFAULT_DEMO_TENANT,
) -> tuple[ApiKey, str | None]:
    """
    Idempotently create a demo API key.

    Returns:
        (api_key_record, plain_key) where `plain_key` is returned ONLY on initial
        creation and `None` when the key already exists.
    """
    clean_name = name.strip()
    clean_tenant = tenant_id.strip()

    existing = (
        db.query(ApiKey)
        .filter(ApiKey.name == clean_name, ApiKey.tenant_id == clean_tenant)
        .order_by(ApiKey.id.asc())
        .first()
    )
    if existing is not None:
        return existing, None

    return create_api_key(
        db=db,
        name=clean_name,
        rate_limit=rate_limit,
        tenant_id=clean_tenant,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Idempotently seed a demo ModelMux API key")
    parser.add_argument("--name", default=DEFAULT_DEMO_NAME, help=f"Key label (default: {DEFAULT_DEMO_NAME})")
    parser.add_argument("--tenant", default=DEFAULT_DEMO_TENANT, help=f"Tenant ID (default: {DEFAULT_DEMO_TENANT})")
    parser.add_argument(
        "--rate-limit",
        type=int,
        default=DEFAULT_DEMO_RATE_LIMIT,
        help=f"Requests per minute (default: {DEFAULT_DEMO_RATE_LIMIT})",
    )
    args = parser.parse_args()

    init_db()
    safe_db_url = redact_url_password(DATABASE_URL)

    db = SessionLocal()
    try:
        record, plain_key = seed_demo_api_key(
            db=db,
            name=args.name,
            rate_limit=args.rate_limit,
            tenant_id=args.tenant,
        )

        print("\n" + "=" * 68)
        if plain_key is None:
            print(" [ModelMux] DEMO API KEY ALREADY EXISTS (IDEMPOTENT NO-OP)")
            print("=" * 68)
            print(f" Database:    {safe_db_url}")
            print(f" ID:          {record.id}")
            print(f" Name:        {record.name}")
            print(f" Tenant ID:   {record.tenant_id}")
            print(f" Rate Limit:  {record.rate_limit} req/min")
            print(f" Active:      {record.active}")
            print(f" Hash (DB):   {record.key_hash[:16]}...{record.key_hash[-8:]} (SHA-256)")
            print("-" * 68)
            print(" The plaintext key is only displayed once when first created.")
            print(" To issue a new key, run: python scripts/create_api_key.py --name <name>")
            print("=" * 68 + "\n")
            return

        print(" [ModelMux] DEMO API KEY SEEDED SUCCESSFULLY")
        print("=" * 68)
        print(f" Database:    {safe_db_url}")
        print(f" ID:          {record.id}")
        print(f" Name:        {record.name}")
        print(f" Tenant ID:   {record.tenant_id}")
        print(f" Rate Limit:  {record.rate_limit} req/min")
        print(f" Active:      {record.active}")
        print(f" Hash (DB):   {record.key_hash[:16]}...{record.key_hash[-8:]} (SHA-256)")
        print("-" * 68)
        print(" YOUR DEMO API KEY (SHOWN ONCE):")
        print(f"   {plain_key}")
        print("-" * 68)
        print(" Copy this key now and pass it in: Authorization: Bearer <KEY>")
        print(" See docs/examples.md for ready-to-run curl commands.")
        print("=" * 68 + "\n")
    finally:
        db.close()


if __name__ == "__main__":
    main()
