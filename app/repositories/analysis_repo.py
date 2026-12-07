"""
app/repositories/analysis_repo.py
---------------------------------
SQL-only repositories and ORM models for `analysis_runs` (M12),
`analysis_metrics` (M08), and `findings` (M09/M10).
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AnalysisRun(Base):
    """Single analysis execution for an application + submission."""

    __tablename__ = "analysis_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('RUNNING', 'AWAITING_DECISION', 'COMPLETED', 'FAILED', 'SUPERSEDED')",
            name="ck_analysis_runs_status",
        ),
        Index("ix_analysis_runs_application_id", "application_id"),
        Index("ix_analysis_runs_submission_id", "submission_id"),
        Index("ix_analysis_runs_policy_profile_id", "policy_profile_id"),
        Index(
            "uq_analysis_runs_one_active",
            "application_id",
            unique=True,
            postgresql_where=text("status IN ('RUNNING', 'AWAITING_DECISION')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("loan_applications.id", ondelete="RESTRICT"),
        nullable=False,
    )
    submission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submissions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    thread_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    policy_profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("policy_profiles.id", ondelete="RESTRICT"),
        nullable=False,
    )
    prompt_versions: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    llm_provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    risk_tier: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tier_reasons: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    failure_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    awaiting_decision_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AnalysisMetric(Base):
    """Deterministic financial metric computed by M08."""

    __tablename__ = "analysis_metrics"
    __table_args__ = (
        CheckConstraint(
            "unit IN ('INR', 'RATIO', 'COUNT', 'MONTHS', 'DAYS')",
            name="ck_analysis_metrics_unit",
        ),
        Index("ix_analysis_metrics_analysis_run_id", "analysis_run_id"),
        Index(
            "uq_analysis_metrics_run_key_period",
            "analysis_run_id",
            "metric_key",
            text("COALESCE(period, '')"),
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    metric_key: Mapped[str] = mapped_column(String(80), nullable=False)
    period: Mapped[str | None] = mapped_column(String(7), nullable=True)
    value: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    unit: Mapped[str] = mapped_column(String(10), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class Finding(Base):
    """Reconciliation, policy, AI qualitative, or system finding with evidence citations."""

    __tablename__ = "findings"
    __table_args__ = (
        CheckConstraint(
            "category IN ('DECLARED_VS_PROVEN', 'CROSS_DOCUMENT', 'BANKING_BEHAVIOUR', "
            "'IDENTITY', 'COMPLETENESS', 'POLICY_LIMIT', 'QUALITATIVE', 'SYSTEM')",
            name="ck_findings_category",
        ),
        CheckConstraint(
            "severity IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')",
            name="ck_findings_severity",
        ),
        CheckConstraint(
            "source IN ('RULE', 'AI', 'SYSTEM')",
            name="ck_findings_source",
        ),
        Index("ix_findings_analysis_run_id", "analysis_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    code: Mapped[str] = mapped_column(String(80), nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(10), nullable=False)
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    values: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    policy_rule_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


async def insert_analysis_run(db: AsyncSession, run: AnalysisRun) -> AnalysisRun:
    """Insert an AnalysisRun into the session and flush."""
    db.add(run)
    await db.flush()
    return run


async def get_analysis_run_by_id(
    db: AsyncSession, analysis_run_id: uuid.UUID
) -> AnalysisRun | None:
    """Fetch an AnalysisRun by UUID."""
    stmt = select(AnalysisRun).where(AnalysisRun.id == analysis_run_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_latest_run_for_application(
    db: AsyncSession, application_id: uuid.UUID
) -> AnalysisRun | None:
    """Fetch the most recently started AnalysisRun for an application."""
    stmt = (
        select(AnalysisRun)
        .where(AnalysisRun.application_id == application_id)
        .order_by(AnalysisRun.started_at.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def list_runs_for_application(
    db: AsyncSession, application_id: uuid.UUID
) -> list[AnalysisRun]:
    """List all AnalysisRun rows for an application ordered newest first."""
    stmt = (
        select(AnalysisRun)
        .where(AnalysisRun.application_id == application_id)
        .order_by(AnalysisRun.started_at.desc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def insert_analysis_metrics(
    db: AsyncSession, metrics: list[AnalysisMetric]
) -> list[AnalysisMetric]:
    """Insert AnalysisMetric rows into the session and flush."""
    db.add_all(metrics)
    await db.flush()
    return metrics


async def list_metrics_for_run(
    db: AsyncSession, analysis_run_id: uuid.UUID
) -> list[AnalysisMetric]:
    """List all metrics for an analysis run."""
    stmt = (
        select(AnalysisMetric)
        .where(AnalysisMetric.analysis_run_id == analysis_run_id)
        .order_by(AnalysisMetric.metric_key.asc(), AnalysisMetric.period.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def insert_findings(db: AsyncSession, findings: list[Finding]) -> list[Finding]:
    """Insert Finding rows into the session and flush."""
    db.add_all(findings)
    await db.flush()
    return findings


async def list_findings_for_run(
    db: AsyncSession,
    analysis_run_id: uuid.UUID,
    *,
    severity: str | None = None,
    source: str | None = None,
) -> list[Finding]:
    """List findings for an analysis run with optional severity/source filters."""
    stmt = select(Finding).where(Finding.analysis_run_id == analysis_run_id)
    if severity is not None:
        stmt = stmt.where(Finding.severity == severity)
    if source is not None:
        stmt = stmt.where(Finding.source == source)
    stmt = stmt.order_by(Finding.created_at.asc())
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_active_runs_for_application(
    db: AsyncSession, application_id: uuid.UUID
) -> list[AnalysisRun]:
    """RUNNING / AWAITING_DECISION runs of an application (at most one), locked."""
    stmt = (
        select(AnalysisRun)
        .where(
            AnalysisRun.application_id == application_id,
            AnalysisRun.status.in_(("RUNNING", "AWAITING_DECISION")),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())
