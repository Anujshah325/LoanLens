"""
app/repositories/applications_repo.py
-------------------------------------
SQL-only repository and ORM model for `loan_applications` (M03).
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.domain.enums import ApplicationStatus
from app.repositories.analysis_repo import AnalysisRun
from app.repositories.decisions_repo import Decision
from app.repositories.submissions_repo import Submission


class LoanApplication(Base):
    """MSME loan application with declared figures and workflow status."""

    __tablename__ = "loan_applications"
    __table_args__ = (
        CheckConstraint(
            "status IN ('DRAFT', 'SUBMITTED', 'PROCESSING', 'IN_REVIEW', "
            "'REFERRED_FOR_SANCTION', 'REJECTED', 'FAILED')",
            name="ck_loan_applications_status",
        ),
        CheckConstraint("requested_amount > 0", name="ck_loan_applications_amount_pos"),
        CheckConstraint("requested_tenure_months > 0", name="ck_loan_applications_tenure_pos"),
        CheckConstraint(
            "declared_monthly_revenue >= 0", name="ck_loan_applications_revenue_nonneg"
        ),
        CheckConstraint(
            "declared_existing_emi_total >= 0", name="ck_loan_applications_emi_nonneg"
        ),
        Index("ix_loan_applications_status_created_at", "status", "created_at"),
        Index("ix_loan_applications_created_by", "created_by"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    external_ref: Mapped[str | None] = mapped_column(String(100), nullable=True, unique=True)
    policy_profile_key: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=str(ApplicationStatus.DRAFT)
    )
    business_name: Mapped[str] = mapped_column(String(300), nullable=False)
    applicant_name: Mapped[str] = mapped_column(String(200), nullable=False)
    declared_pan: Mapped[str | None] = mapped_column(String(10), nullable=True)
    declared_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    requested_amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    requested_tenure_months: Mapped[int] = mapped_column(Integer, nullable=False)
    requested_interest_rate_annual: Mapped[Decimal | None] = mapped_column(
        Numeric(9, 6), nullable=True
    )
    declared_monthly_revenue: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    declared_annual_turnover: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 2), nullable=True
    )
    declared_existing_emi_total: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0.00")
    )
    loan_purpose: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reviewers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


async def insert_application(db: AsyncSession, app_row: LoanApplication) -> LoanApplication:
    """Insert a LoanApplication row into the session and flush."""
    db.add(app_row)
    await db.flush()
    return app_row


async def get_application_by_id(
    db: AsyncSession, application_id: uuid.UUID
) -> LoanApplication | None:
    """Fetch a loan application by UUID."""
    stmt = select(LoanApplication).where(LoanApplication.id == application_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_application_by_id_for_update(
    db: AsyncSession, application_id: uuid.UUID
) -> LoanApplication | None:
    """Fetch and row-lock a loan application (SELECT ... FOR UPDATE) for state transitions."""
    stmt = (
        select(LoanApplication)
        .where(LoanApplication.id == application_id)
        .with_for_update()
        # Refresh an instance already in the session's identity map; otherwise a row read
        # earlier in the same transaction keeps its stale status despite the lock.
        .execution_options(populate_existing=True)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_application_by_external_ref(
    db: AsyncSession, external_ref: str
) -> LoanApplication | None:
    """Fetch a loan application by lender external reference."""
    stmt = select(LoanApplication).where(LoanApplication.external_ref == external_ref)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def list_applications(
    db: AsyncSession,
    *,
    status: str | None = None,
    policy_profile_key: str | None = None,
    min_tier: int | None = None,
    created_by: uuid.UUID | None = None,
    limit: int = 50,
    cursor_tier: int | None = None,
    cursor_created_at: datetime | None = None,
    cursor_id: uuid.UUID | None = None,
) -> list[tuple[LoanApplication, int | None]]:
    """
    List loan applications with optional filters, current risk_tier, and keyset cursor.
    When status == 'IN_REVIEW', orders by risk_tier DESC NULLS LAST, created_at ASC, id ASC.
    Otherwise orders by created_at DESC, id DESC.
    """
    latest_run_sq = (
        select(
            AnalysisRun.application_id.label("application_id"),
            AnalysisRun.risk_tier.label("risk_tier"),
        )
        .distinct(AnalysisRun.application_id)
        .order_by(AnalysisRun.application_id, AnalysisRun.started_at.desc())
        .subquery()
    )

    stmt = select(LoanApplication, latest_run_sq.c.risk_tier).outerjoin(
        latest_run_sq, latest_run_sq.c.application_id == LoanApplication.id
    )

    if status is not None:
        stmt = stmt.where(LoanApplication.status == status)
    if policy_profile_key is not None:
        stmt = stmt.where(LoanApplication.policy_profile_key == policy_profile_key)
    if min_tier is not None:
        stmt = stmt.where(latest_run_sq.c.risk_tier >= min_tier)
    if created_by is not None:
        stmt = stmt.where(LoanApplication.created_by == created_by)

    if status == str(ApplicationStatus.IN_REVIEW):
        tier_expr = func.coalesce(latest_run_sq.c.risk_tier, 0)
        if cursor_tier is not None and cursor_created_at is not None and cursor_id is not None:
            stmt = stmt.where(
                (tier_expr < cursor_tier)
                | (
                    (tier_expr == cursor_tier)
                    & (
                        (LoanApplication.created_at > cursor_created_at)
                        | (
                            (LoanApplication.created_at == cursor_created_at)
                            & (LoanApplication.id > cursor_id)
                        )
                    )
                )
            )
        stmt = stmt.order_by(
            tier_expr.desc(),
            LoanApplication.created_at.asc(),
            LoanApplication.id.asc(),
        )
    else:
        if cursor_created_at is not None and cursor_id is not None:
            stmt = stmt.where(
                (LoanApplication.created_at < cursor_created_at)
                | (
                    (LoanApplication.created_at == cursor_created_at)
                    & (LoanApplication.id < cursor_id)
                )
            )
        stmt = stmt.order_by(LoanApplication.created_at.desc(), LoanApplication.id.desc())

    stmt = stmt.limit(limit)
    result = await db.execute(stmt)
    return [(row[0], row[1]) for row in result.all()]


async def get_latest_submissions_for_apps(
    db: AsyncSession, application_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Submission]:
    """Batch-fetch the latest submission version for each application_id."""
    if not application_ids:
        return {}
    stmt = (
        select(Submission)
        .where(Submission.application_id.in_(application_ids))
        .distinct(Submission.application_id)
        .order_by(Submission.application_id, Submission.version_no.desc())
    )
    result = await db.execute(stmt)
    return {sub.application_id: sub for sub in result.scalars().all()}


async def get_latest_runs_for_apps(
    db: AsyncSession, application_ids: list[uuid.UUID]
) -> dict[uuid.UUID, AnalysisRun]:
    """Batch-fetch the latest AnalysisRun for each application_id."""
    if not application_ids:
        return {}
    stmt = (
        select(AnalysisRun)
        .where(AnalysisRun.application_id.in_(application_ids))
        .distinct(AnalysisRun.application_id)
        .order_by(AnalysisRun.application_id, AnalysisRun.started_at.desc())
    )
    result = await db.execute(stmt)
    return {run.application_id: run for run in result.scalars().all()}


async def get_decisions_for_apps(
    db: AsyncSession, application_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Decision]:
    """Batch-fetch the latest Decision for each application_id."""
    if not application_ids:
        return {}
    stmt = (
        select(Decision)
        .where(Decision.application_id.in_(application_ids))
        .distinct(Decision.application_id)
        .order_by(Decision.application_id, Decision.decided_at.desc())
    )
    result = await db.execute(stmt)
    return {dec.application_id: dec for dec in result.scalars().all()}
