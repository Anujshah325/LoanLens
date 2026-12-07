"""
app/repositories/reviewers_repo.py
----------------------------------
SQL-only repository and ORM model for `reviewers` (M02).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    String,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.domain.enums import ReviewerRole


class Reviewer(Base):
    """Authenticated lender user or intake system with role and hashed API key."""

    __tablename__ = "reviewers"
    __table_args__ = (
        UniqueConstraint("email", name="uq_reviewers_email"),
        UniqueConstraint("api_key_prefix", name="uq_reviewers_api_key_prefix"),
        CheckConstraint("role IN ('ADMIN', 'UNDERWRITER', 'INTAKE')", name="ck_reviewers_role"),
        Index("ix_reviewers_role_active", "role", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    api_key_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    api_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


async def insert_reviewer(db: AsyncSession, reviewer: Reviewer) -> Reviewer:
    """Insert a new Reviewer into the session and flush."""
    db.add(reviewer)
    await db.flush()
    return reviewer


async def get_reviewer_by_id(db: AsyncSession, reviewer_id: uuid.UUID) -> Reviewer | None:
    """Fetch a reviewer by UUID."""
    stmt = select(Reviewer).where(Reviewer.id == reviewer_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_reviewer_by_prefix(db: AsyncSession, prefix: str) -> Reviewer | None:
    """Fetch a reviewer by the 12-character API key prefix."""
    stmt = select(Reviewer).where(Reviewer.api_key_prefix == prefix)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_reviewer_by_email(db: AsyncSession, email: str) -> Reviewer | None:
    """Fetch a reviewer by email address (case-exact)."""
    stmt = select(Reviewer).where(Reviewer.email == email)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def list_reviewers(
    db: AsyncSession,
    *,
    limit: int = 50,
    cursor_created_at: datetime | None = None,
    cursor_id: uuid.UUID | None = None,
) -> list[Reviewer]:
    """List reviewers ordered by created_at DESC, id DESC with optional keyset cursor."""
    stmt = select(Reviewer)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            (Reviewer.created_at < cursor_created_at)
            | ((Reviewer.created_at == cursor_created_at) & (Reviewer.id < cursor_id))
        )
    stmt = stmt.order_by(Reviewer.created_at.desc(), Reviewer.id.desc()).limit(limit)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def count_active_admins(db: AsyncSession, *, exclude_id: uuid.UUID | None = None) -> int:
    """Return the count of active ADMIN reviewers, optionally excluding one reviewer."""
    stmt = select(func.count(Reviewer.id)).where(
        Reviewer.role == str(ReviewerRole.ADMIN),
        Reviewer.is_active.is_(True),
    )
    if exclude_id is not None:
        stmt = stmt.where(Reviewer.id != exclude_id)
    result = await db.execute(stmt)
    return int(result.scalar_one() or 0)
