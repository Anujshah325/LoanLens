"""
app/repositories/policies_repo.py
---------------------------------
SQL-only repository and ORM model for `policy_profiles` (M11).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, String, UniqueConstraint, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PolicyProfile(Base):
    """Versioned lender credit policy profile snapshot loaded from YAML."""

    __tablename__ = "policy_profiles"
    __table_args__ = (
        UniqueConstraint("profile_key", "version", name="uq_policy_profiles_key_version"),
        Index("ix_policy_profiles_profile_key", "profile_key"),
        Index(
            "uq_policy_profiles_one_active",
            "profile_key",
            unique=True,
            postgresql_where=text("is_active IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    profile_key: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


async def insert_policy_profile(db: AsyncSession, profile: PolicyProfile) -> PolicyProfile:
    """Add a PolicyProfile row to the session and flush."""
    db.add(profile)
    await db.flush()
    return profile


async def get_active_policy_profile(
    db: AsyncSession, profile_key: str
) -> PolicyProfile | None:
    """Fetch the active policy profile for a given `profile_key`."""
    stmt = select(PolicyProfile).where(
        PolicyProfile.profile_key == profile_key,
        PolicyProfile.is_active.is_(True),
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_policy_profile_by_version(
    db: AsyncSession, profile_key: str, version: str
) -> PolicyProfile | None:
    """Fetch a specific (profile_key, version) policy profile."""
    stmt = select(PolicyProfile).where(
        PolicyProfile.profile_key == profile_key,
        PolicyProfile.version == version,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_policy_profile_by_id(
    db: AsyncSession, profile_id: uuid.UUID
) -> PolicyProfile | None:
    """Fetch a policy profile by UUID."""
    stmt = select(PolicyProfile).where(PolicyProfile.id == profile_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def list_active_policy_profiles(db: AsyncSession) -> list[PolicyProfile]:
    """List all active policy profiles ordered by profile_key ascending."""
    stmt = (
        select(PolicyProfile)
        .where(PolicyProfile.is_active.is_(True))
        .order_by(PolicyProfile.profile_key.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def deactivate_policy_profiles(db: AsyncSession, profile_key: str) -> None:
    """Mark all existing versions of `profile_key` inactive before activating a new one."""
    stmt = (
        update(PolicyProfile)
        .where(PolicyProfile.profile_key == profile_key, PolicyProfile.is_active.is_(True))
        .values(is_active=False)
    )
    await db.execute(stmt)
