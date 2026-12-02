"""
Real PostgreSQL tests for policy profile snapshotting (M11 §4, P1-03).
Skipped unless TEST_DATABASE_URL is set (same setup as test_audit_postgres.py).
"""

import asyncio
import os
import sys
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.engine.policy import PolicyValidationError
from app.repositories.audit_repo import AuditEvent
from app.repositories.policies_repo import PolicyProfile
from app.services.audit_service import verify_events_chain
from app.services.policy_service import get_active_profile, load_profiles_from_dir, sync_profiles

TEST_DB_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]
PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"
WC = PROFILES_DIR / "working_capital_small.yaml"


@pytest_asyncio.fixture
async def session_factory():
    assert TEST_DB_URL is not None
    sync_url = TEST_DB_URL.replace("postgresql+psycopg://", "postgresql://")
    db_name = sync_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if "test" not in db_name.lower():
        pytest.fail(f"Refusing to reset non-test database '{db_name}'.")
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", sync_url)
    url = (
        TEST_DB_URL
        if TEST_DB_URL.startswith("postgresql+psycopg://")
        else TEST_DB_URL.replace("postgresql://", "postgresql+psycopg://")
    )
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(cfg, "head")
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


def _dir_with(tmp_path: Path, name: str, text_: str) -> Path:
    d = tmp_path / name
    d.mkdir()
    (d / "working_capital_small.yaml").write_text(text_, encoding="utf-8")
    return d


@pytest.mark.asyncio
async def test_sync_lifecycle_versions_hash_and_audit(session_factory, tmp_path: Path):
    original = WC.read_text("utf-8")

    # 1. First load inserts both shipped profiles, active, with audit events.
    async with session_factory() as db:
        report = await sync_profiles(db, load_profiles_from_dir(PROFILES_DIR))
    assert sorted(report.inserted) == ["term_loan_mid@1.0.0", "working_capital_small@1.0.0"]

    # 2. Re-sync with identical content is a no-op.
    async with session_factory() as db:
        report = await sync_profiles(db, load_profiles_from_dir(PROFILES_DIR))
    assert report.inserted == [] and len(report.unchanged) == 2

    # 3. Changing a value without bumping the version is refused.
    changed = _dir_with(
        tmp_path, "changed", original.replace('foir_max: "0.50"', 'foir_max: "0.55"')
    )
    async with session_factory() as db:
        with pytest.raises(PolicyValidationError, match="without a version bump"):
            await sync_profiles(db, load_profiles_from_dir(changed))

    # 4. Bumping the version inserts v1.1.0, activates it, deactivates v1.0.0; term_loan_mid
    #    is not in this directory, so it gets deactivated (history kept).
    bumped = _dir_with(
        tmp_path,
        "bumped",
        original.replace('foir_max: "0.50"', 'foir_max: "0.55"').replace(
            'version: "1.0.0"', 'version: "1.1.0"'
        ),
    )
    async with session_factory() as db:
        report = await sync_profiles(db, load_profiles_from_dir(bumped))
        assert report.inserted == ["working_capital_small@1.1.0"]
        assert report.deactivated_keys == ["term_loan_mid"]
        row, spec = await get_active_profile(db, "working_capital_small")
        assert row.version == "1.1.0" and str(spec.limits.foir_max) == "0.55"
        versions = (
            await db.execute(
                select(PolicyProfile.version, PolicyProfile.is_active).order_by(
                    PolicyProfile.profile_key, PolicyProfile.version
                )
            )
        ).all()
        assert ("1.0.0", False) in versions and ("1.1.0", True) in versions

    # 5. Rolling the file back to v1.0.0 re-activates the stored v1.0.0 (same hash).
    async with session_factory() as db:
        report = await sync_profiles(
            db, load_profiles_from_dir(_dir_with(tmp_path, "back", original))
        )
        assert report.reactivated == ["working_capital_small@1.0.0"]
        row, _ = await get_active_profile(db, "working_capital_small")
        assert row.version == "1.0.0"

    # Audit: every insert/re-activation is recorded and the chain is intact.
    async with session_factory() as db:
        events = (
            (
                await db.execute(
                    select(AuditEvent.payload)
                    .where(AuditEvent.event_type == "POLICY_PROFILE_LOADED")
                    .order_by(AuditEvent.seq)
                )
            )
            .scalars()
            .all()
        )
        assert [(e["profile_key"], e["version"], e["action"]) for e in events] == [
            ("term_loan_mid", "1.0.0", "LOADED"),
            ("working_capital_small", "1.0.0", "LOADED"),
            ("working_capital_small", "1.1.0", "LOADED"),
            ("working_capital_small", "1.0.0", "REACTIVATED"),
        ]
        assert (await verify_events_chain(db))["chain_intact"] is True
