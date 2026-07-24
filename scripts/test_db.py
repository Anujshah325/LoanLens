"""
scripts/test_db.py
------------------
Manual connectivity check for PostgreSQL (sync + async).
Run with: uv run python scripts/test_db.py
"""
import asyncio
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine
from app.core.config import settings


def test_sync_connection():
    print("Attempting SYNC connection...")
    engine = create_engine(settings.sync_database_url, echo=False)
    try:
        with engine.connect() as conn:
            print("✓ SYNC connection successful.")
    except Exception as e:
        print(f"✗ SYNC connection failed: {e}")


async def test_async_connection():
    print("Attempting ASYNC connection...")
    engine = create_async_engine(settings.async_database_url, echo=False)
    try:
        async with engine.begin() as conn:
            print("✓ ASYNC connection successful.")
    except Exception as e:
        print(f"✗ ASYNC connection failed: {e}")


if __name__ == "__main__":
    test_sync_connection()
    asyncio.run(test_async_connection())
