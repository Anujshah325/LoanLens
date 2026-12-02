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
    select,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.domain.enums import ApplicationStatus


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
    created_by: uuid.UUID | None = None,
    limit: int = 50,
    cursor_created_at: datetime | None = None,
    cursor_id: uuid.UUID | None = None,
) -> list[LoanApplication]:
    """List loan applications with optional filters and keyset cursor."""
    stmt = select(LoanApplication)
    if status is not None:
        stmt = stmt.where(LoanApplication.status == status)
    if policy_profile_key is not None:
        stmt = stmt.where(LoanApplication.policy_profile_key == policy_profile_key)
    if created_by is not None:
        stmt = stmt.where(LoanApplication.created_by == created_by)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            (LoanApplication.created_at < cursor_created_at)
            | ((LoanApplication.created_at == cursor_created_at) & (LoanApplication.id < cursor_id))
        )
    stmt = stmt.order_by(LoanApplication.created_at.desc(), LoanApplication.id.desc()).limit(limit)
    result = await db.execute(stmt)
    return list(result.scalars().all())
