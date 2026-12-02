"""
app/repositories/decisions_repo.py
----------------------------------
SQL-only repositories and ORM models for `decisions` and `credit_memos` (M13).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Decision(Base):
    """Immutable underwriter decision recorded for one AnalysisRun."""

    __tablename__ = "decisions"
    __table_args__ = (
        CheckConstraint("decision IN ('APPROVED', 'REJECTED')", name="ck_decisions_decision"),
        CheckConstraint(
            "resulting_status IN ('REFERRED_FOR_SANCTION', 'REJECTED')",
            name="ck_decisions_resulting_status",
        ),
        Index("ix_decisions_application_id", "application_id"),
        Index("ix_decisions_reviewer_id", "reviewer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("loan_applications.id", ondelete="RESTRICT"),
        nullable=False,
    )
    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_runs.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    decision: Mapped[str] = mapped_column(String(10), nullable=False)
    comments: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reviewers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resulting_status: Mapped[str] = mapped_column(String(30), nullable=False)


class CreditMemo(Base):
    """Draft or final credit memo generated for an AnalysisRun."""

    __tablename__ = "credit_memos"
    __table_args__ = (
        UniqueConstraint("analysis_run_id", "version", name="uq_credit_memos_run_version"),
        Index("ix_credit_memos_application_id", "application_id"),
        Index("ix_credit_memos_analysis_run_id", "analysis_run_id"),
        Index("ix_credit_memos_decision_id", "decision_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("loan_applications.id", ondelete="RESTRICT"),
        nullable=False,
    )
    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    decision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("decisions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


async def insert_decision(db: AsyncSession, decision: Decision) -> Decision:
    """Insert a Decision row into the session and flush."""
    db.add(decision)
    await db.flush()
    return decision


async def get_decision_for_application(
    db: AsyncSession, application_id: uuid.UUID
) -> Decision | None:
    """Fetch the recorded decision for an application, if any."""
    stmt = (
        select(Decision)
        .where(Decision.application_id == application_id)
        .order_by(Decision.decided_at.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def insert_credit_memo(db: AsyncSession, memo: CreditMemo) -> CreditMemo:
    """Insert a CreditMemo row into the session and flush."""
    db.add(memo)
    await db.flush()
    return memo


async def get_latest_memo_for_run(
    db: AsyncSession, analysis_run_id: uuid.UUID
) -> CreditMemo | None:
    """Fetch the latest CreditMemo version for an analysis run."""
    stmt = (
        select(CreditMemo)
        .where(CreditMemo.analysis_run_id == analysis_run_id)
        .order_by(CreditMemo.version.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()
