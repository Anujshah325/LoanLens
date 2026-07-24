import uuid
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base, Mapped, mapped_column
from sqlalchemy import String, DateTime, Integer, Text, text, select
from sqlalchemy.dialects.postgresql import UUID, JSONB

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
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    structured_data: Mapped[dict] = mapped_column(JSONB, nullable=False)
    extracted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class StrictAuditLedger(Base):
    __tablename__ = "strict_audit_ledger"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workflow_thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    borrower_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    action_type: Mapped[str] = mapped_column(Text, nullable=False)
    risk_tier: Mapped[int] = mapped_column(Integer, nullable=False)
    proposed_diff: Mapped[dict] = mapped_column(JSONB, nullable=False)
    ai_reasoning: Mapped[str] = mapped_column(Text, nullable=False)
    human_reviewer_id: Mapped[str] = mapped_column(String(255), nullable=True)
    human_decision: Mapped[str] = mapped_column(Text, nullable=False)
    prev_hash: Mapped[str] = mapped_column(Text, nullable=True)
    self_hash: Mapped[str] = mapped_column(Text, nullable=True)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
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


async def init_db():
    """
    Idempotent schema initialisation. Safe to call on every server startup.
    Uses CREATE IF NOT EXISTS / CREATE OR REPLACE so no data is ever dropped.
    Includes inline migrations for schema evolution (column renames, etc.).
    """
    async with engine.begin() as conn:
        # --- Migration: rename raw_s3_path → file_path if the old column exists.
        # SQLAlchemy create_all() never alters existing tables, so we handle
        # column renames explicitly with an idempotent DO block.
        await conn.execute(text("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'document_evidence'
                    AND column_name = 'raw_s3_path'
                ) THEN
                    ALTER TABLE document_evidence
                    RENAME COLUMN raw_s3_path TO file_path;
                END IF;
            END
            $$;
        """))

        # Create any missing tables. Existing tables and their data are untouched.
        await conn.run_sync(Base.metadata.create_all)

        # Enable pgcrypto for SHA-256 hashing in the audit trigger.
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto;"))

        # Cryptographic hash-chain trigger — links each audit entry to the previous.
        trigger_func = """
        CREATE OR REPLACE FUNCTION generate_audit_hash()
        RETURNS trigger AS $$
        DECLARE
            last_hash TEXT;
        BEGIN
            -- Get the hash of the most recent row to form the chain link.
            SELECT self_hash INTO last_hash
            FROM strict_audit_ledger
            ORDER BY seq DESC
            LIMIT 1;

            -- Genesis block: if this is the very first entry, use a fixed anchor.
            IF last_hash IS NULL THEN
                NEW.prev_hash := '0000000000000000000000000000000000000000000000000000000000000000';
            ELSE
                NEW.prev_hash := last_hash;
            END IF;

            -- Self-hash includes the row's own content AND the previous hash,
            -- making the chain tamper-evident.
            NEW.self_hash := encode(digest(
                NEW.workflow_thread_id ||
                NEW.action_type ||
                COALESCE(NEW.human_reviewer_id, '') ||
                NEW.human_decision ||
                NEW.prev_hash,
                'sha256'
            ), 'hex');

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
        await conn.execute(text(trigger_func))

        await conn.execute(
            text("DROP TRIGGER IF EXISTS audit_hash_trigger ON strict_audit_ledger;")
        )
        await conn.execute(text("""
            CREATE TRIGGER audit_hash_trigger
            BEFORE INSERT ON strict_audit_ledger
            FOR EACH ROW EXECUTE PROCEDURE generate_audit_hash();
        """))


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


async def save_document_evidence(
    session: AsyncSession,
    borrower_id: str,
    document_type: str,
    file_path: str,
    structured_data: dict,
) -> DocumentEvidence:
    """Saves the deterministic baseline data extracted from a document."""
    new_doc = DocumentEvidence(
        borrower_id=borrower_id,
        document_type=document_type,
        file_path=file_path,
        structured_data=structured_data,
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
        action_type=data["action_type"],
        risk_tier=data["risk_tier"],
        proposed_diff=data["proposed_diff"],
        ai_reasoning=data["ai_reasoning"],
        human_reviewer_id=data.get("human_reviewer_id"),
        human_decision=data["human_decision"],
    )
    session.add(new_entry)
    await session.commit()
    await session.refresh(new_entry)
    return new_entry


async def get_document_evidence(
    session: AsyncSession, borrower_id: str
) -> DocumentEvidence | None:
    """
    Retrieves the MOST RECENT document evidence for a borrower.
    Using ORDER BY + LIMIT 1 ensures this never raises MultipleResultsFound
    if the borrower has uploaded multiple documents.
    """
    stmt = (
        select(DocumentEvidence)
        .where(DocumentEvidence.borrower_id == borrower_id)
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
