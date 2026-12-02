"""
Real PostgreSQL tests for M03 Loan Applications concurrency (FOR UPDATE) and priority sort.
Skipped unless TEST_DATABASE_URL is set (same setup as test_policy_sync_postgres.py).
"""

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.errors import InvalidStateError
from app.domain.enums import ApplicationStatus, ReviewerRole
from app.domain.models import LoanApplicationCreate
from app.repositories.analysis_repo import AnalysisRun
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import Submission
from app.services.application_service import (
    create_application,
    list_applications_view,
    transition,
)
from app.services.audit_service import Actor
from app.services.policy_service import load_profiles_from_dir, sync_profiles
from app.services.reviewer_service import generate_api_key

TEST_DB_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]
PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"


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


@pytest.mark.asyncio
async def test_for_update_blocks_concurrent_conflicting_transition(session_factory):
    """Two concurrent transitions on the same app must serialize via SELECT ... FOR UPDATE."""
    async with session_factory() as db:
        await sync_profiles(db, load_profiles_from_dir(PROFILES_DIR))
        _, prefix, key_hash = generate_api_key()
        intake = Reviewer(
            id=uuid.uuid4(),
            display_name="Intake One",
            email="intake1@example.com",
            role=str(ReviewerRole.INTAKE),
            api_key_prefix=prefix,
            api_key_hash=key_hash,
            is_active=True,
            created_at=datetime.now(UTC),
        )
        db.add(intake)
        await db.commit()

        view = await create_application(
            db,
            reviewer=intake,
            data=LoanApplicationCreate(
                external_ref="PG-CONC-1",
                policy_profile_key="working_capital_small",
                business_name="Concurrent Works",
                applicant_name="Asha",
                requested_amount="500000.00",
                requested_tenure_months=12,
                declared_monthly_revenue="300000.00",
            ),
        )
        await transition(
            db, view.id, ApplicationStatus.SUBMITTED, actor=Actor.system("test"), reason="sub"
        )
        await transition(
            db, view.id, ApplicationStatus.PROCESSING, actor=Actor.system("test"), reason="proc"
        )
        await transition(
            db, view.id, ApplicationStatus.IN_REVIEW, actor=Actor.system("test"), reason="rev"
        )
        await db.commit()

    tx1_locked = asyncio.Event()
    proceed_tx1 = asyncio.Event()

    async def tx1():
        async with session_factory() as s1:
            await transition(
                s1,
                view.id,
                ApplicationStatus.REFERRED_FOR_SANCTION,
                actor=Actor.system("uw1"),
                reason="approve",
            )
            tx1_locked.set()
            await proceed_tx1.wait()
            await s1.commit()

    async def tx2():
        await tx1_locked.wait()
        async with session_factory() as s2:
            with pytest.raises(InvalidStateError):
                await transition(
                    s2,
                    view.id,
                    ApplicationStatus.REJECTED,
                    actor=Actor.system("uw2"),
                    reason="reject",
                )
            await s2.rollback()

    t1 = asyncio.create_task(tx1())
    t2 = asyncio.create_task(tx2())
    await tx1_locked.wait()
    await asyncio.sleep(0.05)
    proceed_tx1.set()
    await asyncio.gather(t1, t2)


@pytest.mark.asyncio
async def test_in_review_list_orders_tier_desc_then_oldest_first(session_factory):
    """Real PostgreSQL verifies DISTINCT ON + IN_REVIEW priority sort order."""
    async with session_factory() as db:
        reports = await sync_profiles(db, load_profiles_from_dir(PROFILES_DIR))
        assert reports is not None
        _, prefix, key_hash = generate_api_key()
        uw = Reviewer(
            id=uuid.uuid4(),
            display_name="UW",
            email="uw@example.com",
            role=str(ReviewerRole.UNDERWRITER),
            api_key_prefix=prefix,
            api_key_hash=key_hash,
            is_active=True,
            created_at=datetime.now(UTC),
        )
        db.add(uw)
        await db.commit()

        from sqlalchemy import select

        from app.repositories.applications_repo import LoanApplication
        from app.repositories.policies_repo import PolicyProfile

        prof_id = (
            await db.execute(
                select(PolicyProfile.id).where(
                    PolicyProfile.profile_key == "working_capital_small"
                )
            )
        ).scalar_one()

        base = datetime(2026, 1, 1, tzinfo=UTC)
        specs = [
            ("OLD-T2", 2, base),
            ("NEW-T4", 4, base + timedelta(hours=2)),
            ("OLD-T4", 4, base + timedelta(hours=1)),
        ]
        for ref, tier, ts in specs:
            app_row = LoanApplication(
                id=uuid.uuid4(),
                external_ref=ref,
                policy_profile_key="working_capital_small",
                status=str(ApplicationStatus.IN_REVIEW),
                business_name=ref,
                applicant_name="Tester",
                requested_amount=Decimal("400000.00"),
                requested_tenure_months=12,
                declared_monthly_revenue=Decimal("200000.00"),
                created_by=uw.id,
                created_at=ts,
                updated_at=ts,
            )
            db.add(app_row)
            await db.flush()
            # analysis_runs.submission_id is NOT NULL: every run belongs to a submission.
            sub = Submission(
                id=uuid.uuid4(),
                application_id=app_row.id,
                version_no=1,
                status="PROCESSED",
                file_count=1,
                uploaded_by=uw.id,
                created_at=ts,
            )
            db.add(sub)
            await db.flush()
            db.add(
                AnalysisRun(
                    id=uuid.uuid4(),
                    application_id=app_row.id,
                    submission_id=sub.id,
                    thread_id=f"thr-{ref}",
                    status="COMPLETED",
                    policy_profile_id=prof_id,
                    prompt_versions={},
                    risk_tier=tier,
                    started_at=ts,
                )
            )
        await db.commit()

        views, next_cur = await list_applications_view(
            db, reviewer=uw, status=ApplicationStatus.IN_REVIEW, limit=2
        )
        assert [v.external_ref for v in views] == ["OLD-T4", "NEW-T4"]
        assert next_cur is not None
        page2, next_cur2 = await list_applications_view(
            db, reviewer=uw, status=ApplicationStatus.IN_REVIEW, limit=2, cursor=next_cur
        )
        assert [v.external_ref for v in page2] == ["OLD-T2"]
        assert next_cur2 is None
