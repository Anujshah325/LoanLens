"""
app/repositories/audit_repo.py
------------------------------
SQL-only repository and ORM model for the append-only `audit_events` ledger (M14).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, FetchedValue, Index, String, select
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AuditEvent(Base):
    """Append-only, hash-chained audit event (seq, prev_hash, self_hash set by trigger)."""

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_application_id", "application_id"),
        Index("ix_audit_events_analysis_run_id", "analysis_run_id"),
    )

    seq: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=False,
        server_default=FetchedValue(),
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, unique=True
    )
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    application_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    analysis_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    actor_type: Mapped[str] = mapped_column(String(10), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    prev_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=FetchedValue()
    )
    self_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=FetchedValue()
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


async def insert_audit_event(db: AsyncSession, event: AuditEvent) -> AuditEvent:
    """Add an AuditEvent to the caller's session and flush so trigger fields populate."""
    db.add(event)
    await db.flush()
    return event


async def get_audit_event_by_seq(db: AsyncSession, seq: int) -> AuditEvent | None:
    """Fetch a single audit event by its global sequence number."""
    stmt = select(AuditEvent).where(AuditEvent.seq == seq)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_audit_events_batch(
    db: AsyncSession,
    *,
    after_seq: int,
    to_seq: int | None = None,
    limit: int = 1000,
) -> list[AuditEvent]:
    """Fetch a batch of audit events strictly in seq order starting after `after_seq`."""
    stmt = select(AuditEvent).where(AuditEvent.seq > after_seq)
    if to_seq is not None:
        stmt = stmt.where(AuditEvent.seq <= to_seq)
    stmt = stmt.order_by(AuditEvent.seq.asc()).limit(limit)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_audit_events_by_application(
    db: AsyncSession, application_id: uuid.UUID
) -> list[AuditEvent]:
    """Fetch all audit events for a single application ordered by seq ascending."""
    stmt = (
        select(AuditEvent)
        .where(AuditEvent.application_id == application_id)
        .order_by(AuditEvent.seq.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_last_seq_for_application(
    db: AsyncSession, application_id: uuid.UUID
) -> int | None:
    """Return the highest seq recorded for an application, or None if none exist."""
    stmt = (
        select(AuditEvent.seq)
        .where(AuditEvent.application_id == application_id)
        .order_by(AuditEvent.seq.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()
