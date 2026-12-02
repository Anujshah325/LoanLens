"""
Real PostgreSQL integration tests for `audit_events` trigger & Python verifier (M14, P0-02).
Skipped automatically unless TEST_DATABASE_URL is set.
"""

import asyncio
import os
import sys
import uuid

if sys.platform == "win32":
    # psycopg async cannot run on the default ProactorEventLoop on Windows.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.enums import AuditEventType
from app.services.audit_service import Actor, append_event, verify_events_chain

TEST_DB_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]


@pytest_asyncio.fixture
async def pg_session_factory():
    assert TEST_DB_URL is not None
    sync_url = TEST_DB_URL.replace("postgresql+psycopg://", "postgresql://")
    os.environ["POSTGRES_PASSWORD"] = os.environ.get("POSTGRES_PASSWORD", "test")
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", sync_url)

    engine = create_async_engine(
        TEST_DB_URL
        if TEST_DB_URL.startswith("postgresql+psycopg://")
        else TEST_DB_URL.replace("postgresql://", "postgresql+psycopg://")
    )
    # Safety guard (R-19): this fixture wipes the schema, so only run on a database whose
    # name clearly marks it as a throwaway test database.
    db_name = sync_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if "test" not in db_name.lower():
        pytest.fail(f"Refusing to reset non-test database '{db_name}' (name must contain 'test').")

    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(cfg, "head")

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_audit_chain_trigger_concurrent_and_tamper(pg_session_factory):
    app_id = uuid.uuid4()

    async def _write_event(idx: int) -> None:
        async with pg_session_factory() as session:
            await append_event(
                session,
                event_type=AuditEventType.APPLICATION_CREATED,
                actor=Actor.system("test"),
                application_id=app_id,
                payload={"index": idx, "amount": "1000.00"},
            )
            await session.commit()

    # Concurrent inserts must serialize cleanly via pg_advisory_xact_lock
    await asyncio.gather(_write_event(1), _write_event(2), _write_event(3))

    async with pg_session_factory() as session:
        res = await verify_events_chain(session)
        assert res["chain_intact"] is True
        assert res["events_checked"] == 3

        # Direct UPDATE and DELETE must be rejected by trigger
        with pytest.raises(DBAPIError, match="append-only"):
            await session.execute(
                text("UPDATE audit_events SET actor_id = 'tampered' WHERE seq = 1")
            )
        await session.rollback()

        with pytest.raises(DBAPIError, match="append-only"):
            await session.execute(text("DELETE FROM audit_events WHERE seq = 2"))
        await session.rollback()

        # Tamper simulation (disable trigger in test DB, modify payload, re-enable)
        await session.execute(
            text("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update")
        )
        # Pass the JSON as a bound parameter: a literal ':true' inside text() would be
        # parsed by SQLAlchemy as a bind parameter named 'true'.
        await session.execute(
            text("UPDATE audit_events SET payload = CAST(:payload AS jsonb) WHERE seq = 2"),
            {"payload": '{"tampered": true}'},
        )
        await session.execute(
            text("ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_update")
        )
        await session.commit()

        tampered = await verify_events_chain(session)
        assert tampered["chain_intact"] is False
        assert tampered["first_broken_seq"] == 2
        assert {"seq": 2, "problem": "PAYLOAD_HASH_MISMATCH"} in tampered["problems"]
