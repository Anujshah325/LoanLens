import uuid
from datetime import UTC, datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Mapped, declarative_base, mapped_column, relationship

from .config import settings

Base = declarative_base()


class DocumentEvidence(Base):
    __tablename__ = "document_evidence"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    borrower_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    document_type: Mapped[str] = mapped_column(String(100), nullable=False)
    # Named file_path to reflect actual storage (local filesystem, not S3).
    # Nullable for the presigned-URL flow.
    file_path: Mapped[str] = mapped_column(Text, nullable=True)
    file_checksum: Mapped[str] = mapped_column(String(64), nullable=True)  # SHA-256 of the raw file
    structured_data: Mapped[dict] = mapped_column(JSONB, nullable=True)  # made nullable
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="PROCESSING")
    extracted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, default=lambda: datetime.now(UTC)
    )

    audit_logs: Mapped[list["StrictAuditLedger"]] = relationship(
        "StrictAuditLedger", back_populates="document"
    )


class StrictAuditLedger(Base):
    __tablename__ = "strict_audit_ledger"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workflow_thread_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    borrower_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document_evidence.id"), nullable=True
    )
    action_type: Mapped[str] = mapped_column(Text, nullable=False)
    risk_tier: Mapped[int] = mapped_column(Integer, nullable=False)
    proposed_diff: Mapped[dict] = mapped_column(JSONB, nullable=False)
    ai_reasoning: Mapped[str] = mapped_column(Text, nullable=False)
    human_reviewer_id: Mapped[str] = mapped_column(String(255), nullable=True)
    human_decision: Mapped[str] = mapped_column(Text, nullable=False)
    # Bound to the original file.
    file_checksum: Mapped[str] = mapped_column(String(64), nullable=False, default="N/A")
    prev_hash: Mapped[str] = mapped_column(Text, nullable=True)
    self_hash: Mapped[str] = mapped_column(Text, nullable=True)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )

    document: Mapped[Optional["DocumentEvidence"]] = relationship(
        "DocumentEvidence", back_populates="audit_logs"
    )


# pool_pre_ping=True instructs SQLAlchemy to test each connection before use,
# which transparently handles Neon's serverless idle-connection timeouts.
engine = create_async_engine(
    settings.async_database_url,
    echo=False,
    pool_pre_ping=True,
    pool_recycle=300,  # Recycle connections after 5 min, shorter than Neon's timeout.
)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db() -> None:
    """
    Non-destructive database connectivity check at startup.
    Schema migrations are managed explicitly via Alembic (`uv run alembic upgrade head`)
    and never run automatically during app startup.
    """
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
