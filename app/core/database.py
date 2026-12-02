import uuid
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base, Mapped, mapped_column, relationship
from sqlalchemy import (
    String, DateTime, Integer, Text, text, select, ForeignKey
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from typing import List, Optional

from .config import settings

Base = declarative_base()


class DocumentEvidence(Base):
    __tablename__ = "document_evidence"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    borrower_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    document_type: Mapped[str] = mapped_column(String(100), nullable=False)
    # Named file_path to reflect actual storage (local filesystem, not S3).
    file_path: Mapped[str] = mapped_column(Text, nullable=True) # made nullable for presigned URL flow
    file_checksum: Mapped[str] = mapped_column(String(64), nullable=True) # SHA-256 of the raw file
    structured_data: Mapped[dict] = mapped_column(JSONB, nullable=True) # made nullable
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="PROCESSING")
    extracted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, default=lambda: datetime.now(timezone.utc)
    )

    audit_logs: Mapped[List["StrictAuditLedger"]] = relationship("StrictAuditLedger", back_populates="document")


class StrictAuditLedger(Base):
    __tablename__ = "strict_audit_ledger"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workflow_thread_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    borrower_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("document_evidence.id"), nullable=True)
    action_type: Mapped[str] = mapped_column(Text, nullable=False)
    risk_tier: Mapped[int] = mapped_column(Integer, nullable=False)
    proposed_diff: Mapped[dict] = mapped_column(JSONB, nullable=False)
    ai_reasoning: Mapped[str] = mapped_column(Text, nullable=False)
    human_reviewer_id: Mapped[str] = mapped_column(String(255), nullable=True)
    human_decision: Mapped[str] = mapped_column(Text, nullable=False)
    file_checksum: Mapped[str] = mapped_column(String(64), nullable=False, default="N/A") # Bound to original file
    prev_hash: Mapped[str] = mapped_column(Text, nullable=True)
    self_hash: Mapped[str] = mapped_column(Text, nullable=True)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    document: Mapped[Optional["DocumentEvidence"]] = relationship("DocumentEvidence", back_populates="audit_logs")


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


async def save_document_evidence(
    session: AsyncSession,
    borrower_id: str,
    document_type: str,
    file_path: str = None,
    structured_data: dict = None,
    status: str = "PROCESSING",
    doc_id: uuid.UUID = None,
    file_checksum: str = None,
) -> DocumentEvidence:
    """Saves or updates the deterministic baseline data extracted from a document."""
    if doc_id:
        # Check if the document already exists
        result = await session.execute(select(DocumentEvidence).where(DocumentEvidence.id == doc_id))
        doc = result.scalar_one_or_none()
        if doc:
            doc.file_path = file_path
            doc.structured_data = structured_data
            doc.status = status
            if file_checksum:
                doc.file_checksum = file_checksum
            await session.commit()
            await session.refresh(doc)
            return doc
            
    new_doc = DocumentEvidence(
        id=doc_id or uuid.uuid4(),
        borrower_id=borrower_id,
        document_type=document_type,
        file_path=file_path,
        file_checksum=file_checksum,
        structured_data=structured_data,
        status=status,
    )
    session.add(new_doc)
    await session.commit()
    await session.refresh(new_doc)
    return new_doc


async def append_audit_log(session: AsyncSession, data: dict) -> StrictAuditLedger:
    """
    Appends a new row to the strict audit ledger.
    Hash generation is completely deferred to the PostgreSQL trigger,
    keeping the application layer free of cryptographic logic.
    """
    new_entry = StrictAuditLedger(
        workflow_thread_id=data["workflow_thread_id"],
        borrower_id=data["borrower_id"],
        document_id=data.get("document_id"),
        action_type=data["action_type"],
        risk_tier=data["risk_tier"],
        proposed_diff=data["proposed_diff"],
        ai_reasoning=data["ai_reasoning"],
        human_reviewer_id=data.get("human_reviewer_id"),
        human_decision=data["human_decision"],
        file_checksum=data.get("file_checksum", "N/A"),
    )
    session.add(new_entry)
    await session.commit()
    await session.refresh(new_entry)
    return new_entry


async def get_document_evidence(
    session: AsyncSession, borrower_id: str
) -> DocumentEvidence | None:
    """
    Retrieves the MOST RECENT COMPLETED document evidence for a borrower.
    Filters status == 'COMPLETED' (BUG-09) so PROCESSING/FAILED rows are ignored.
    """
    stmt = (
        select(DocumentEvidence)
        .where(
            DocumentEvidence.borrower_id == borrower_id,
            DocumentEvidence.status == "COMPLETED",
        )
        .order_by(DocumentEvidence.extracted_at.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_audit_ledger(session: AsyncSession, borrower_id: str):
    """Retrieves the complete cryptographic audit chain for a specific borrower."""
    stmt = (
        select(StrictAuditLedger)
        .where(StrictAuditLedger.borrower_id == borrower_id)
        .order_by(StrictAuditLedger.seq.asc())
    )
    result = await session.execute(stmt)
    return result.scalars().all()
