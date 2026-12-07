"""
app/repositories/documents_repo.py
----------------------------------
SQL-only repositories and ORM models for `documents` and `submission_pages` (M05, M06).
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    delete,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.repositories.submissions_repo import SubmissionFile
from app.repositories.transactions_repo import BankTransaction

_DOC_TYPES_SQL = (
    "'BANK_STATEMENT', 'GST_RETURN', 'ITR', 'FINANCIAL_STATEMENT', "
    "'BUREAU_REPORT', 'KYC', 'LOAN_STATEMENT', 'APPLICATION_FORM', 'OTHER', 'UNKNOWN'"
)


class Document(Base):
    """Logical document segment within one SubmissionFile (page range)."""

    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(f"doc_type IN ({_DOC_TYPES_SQL})", name="ck_documents_doc_type"),
        CheckConstraint(
            f"declared_doc_type IS NULL OR declared_doc_type IN ({_DOC_TYPES_SQL})",
            name="ck_documents_declared_doc_type",
        ),
        CheckConstraint(
            "text_method IN ('PDF_TEXT', 'LLM_VISION', 'MIXED', 'NONE')",
            name="ck_documents_text_method",
        ),
        CheckConstraint(
            "extraction_status IN ('PENDING', 'EXTRACTED', 'PARTIAL', 'FAILED', 'SKIPPED')",
            name="ck_documents_extraction_status",
        ),
        Index("ix_documents_submission_id", "submission_id"),
        Index("ix_documents_file_id", "file_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    submission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submissions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submission_files.id", ondelete="RESTRICT"),
        nullable=False,
    )
    doc_type: Mapped[str] = mapped_column(String(30), nullable=False)
    declared_doc_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    type_verified: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    page_start: Mapped[int] = mapped_column(Integer, nullable=False)
    page_end: Mapped[int] = mapped_column(Integer, nullable=False)
    text_method: Mapped[str] = mapped_column(String(15), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    extraction_status: Mapped[str] = mapped_column(String(20), nullable=False)
    extraction_summary: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    extractor_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SubmissionPage(Base):
    """Single page within a Submission with submission-wide 1-based numbering."""

    __tablename__ = "submission_pages"
    __table_args__ = (
        UniqueConstraint("submission_id", "page_number", name="uq_submission_pages_sub_page"),
        CheckConstraint(
            "text_method IN ('PDF_TEXT', 'LLM_VISION', 'NONE')",
            name="ck_submission_pages_text_method",
        ),
        CheckConstraint(
            f"detected_type IN ({_DOC_TYPES_SQL})",
            name="ck_submission_pages_detected_type",
        ),
        CheckConstraint(
            "method IN ('RULE', 'LLM', 'DECLARED', 'NONE')",
            name="ck_submission_pages_method",
        ),
        Index("ix_submission_pages_submission_id", "submission_id"),
        Index("ix_submission_pages_file_id", "file_id"),
        Index("ix_submission_pages_document_id", "document_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    submission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submissions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submission_files.id", ondelete="RESTRICT"),
        nullable=False,
    )
    page_in_file: Mapped[int] = mapped_column(Integer, nullable=False)
    page_text: Mapped[str] = mapped_column(Text, nullable=False)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False)
    has_text_layer: Mapped[bool] = mapped_column(Boolean, nullable=False)
    text_method: Mapped[str] = mapped_column(String(15), nullable=False)
    vision_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    vision_prompt_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    detected_type: Mapped[str] = mapped_column(String(30), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    signals: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=True,
    )


async def insert_documents(db: AsyncSession, docs: list[Document]) -> list[Document]:
    """Insert Document rows into the session and flush."""
    db.add_all(docs)
    await db.flush()
    return docs


async def list_documents_for_submission(
    db: AsyncSession, submission_id: uuid.UUID
) -> list[Document]:
    """List documents for a submission ordered by page_start ASC."""
    stmt = (
        select(Document)
        .where(Document.submission_id == submission_id)
        .order_by(Document.page_start.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def insert_submission_pages(
    db: AsyncSession, pages: list[SubmissionPage]
) -> list[SubmissionPage]:
    """Insert SubmissionPage rows into the session and flush."""
    db.add_all(pages)
    await db.flush()
    return pages


async def get_submission_page(
    db: AsyncSession, submission_id: uuid.UUID, page_number: int
) -> SubmissionPage | None:
    """Fetch a specific page by submission_id and 1-based page_number."""
    stmt = select(SubmissionPage).where(
        SubmissionPage.submission_id == submission_id,
        SubmissionPage.page_number == page_number,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def list_pages_for_submission(
    db: AsyncSession, submission_id: uuid.UUID
) -> list[SubmissionPage]:
    """List all pages for a submission ordered by page_number ASC."""
    stmt = (
        select(SubmissionPage)
        .where(SubmissionPage.submission_id == submission_id)
        .order_by(SubmissionPage.page_number.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


# --- idempotent writes for the splitter (M05 via M04 ingestion) ----------------------------


async def upsert_documents(db: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Insert or update documents by (deterministic) id; created_at is kept on update."""
    if not rows:
        return
    stmt = pg_insert(Document).values(rows)
    updatable = {c: stmt.excluded[c] for c in rows[0] if c not in ("id", "created_at")}
    await db.execute(stmt.on_conflict_do_update(index_elements=["id"], set_=updatable))


async def upsert_submission_pages(db: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Insert or update pages on (submission_id, page_number)."""
    if not rows:
        return
    stmt = pg_insert(SubmissionPage).values(rows)
    updatable = {
        c: stmt.excluded[c] for c in rows[0] if c not in ("id", "submission_id", "page_number")
    }
    await db.execute(
        stmt.on_conflict_do_update(constraint="uq_submission_pages_sub_page", set_=updatable)
    )


async def delete_stale_split_rows(
    db: AsyncSession,
    submission_id: uuid.UUID,
    *,
    keep_document_ids: set[uuid.UUID],
    max_page_number: int,
) -> None:
    """Remove pages/documents an earlier run of the SAME (not yet processed) submission produced
    but this run did not. Only derived rows of an in-progress submission are touched; nothing
    downstream references them before the submission is PROCESSED."""
    await db.execute(
        delete(SubmissionPage).where(
            SubmissionPage.submission_id == submission_id,
            SubmissionPage.page_number > max_page_number,
        )
    )
    stale_documents = select(Document.id).where(
        Document.submission_id == submission_id,
        Document.id.not_in(keep_document_ids) if keep_document_ids else True,
    )
    # Transactions reference documents (ON DELETE RESTRICT): remove the stale ones first.
    await db.execute(
        delete(BankTransaction).where(BankTransaction.document_id.in_(stale_documents))
    )
    await db.execute(
        delete(Document).where(
            Document.submission_id == submission_id,
            Document.id.not_in(keep_document_ids) if keep_document_ids else True,
        )
    )


async def load_vision_cache(
    db: AsyncSession,
    *,
    checksums: list[str],
    prompt_version: str,
) -> list[tuple[str, SubmissionPage]]:
    """Load prior LLM_VISION transcriptions keyed by file checksum (re-runs skip VLM calls)."""
    if not checksums:
        return []
    stmt = (
        select(SubmissionFile.file_checksum, SubmissionPage)
        .join(SubmissionPage, SubmissionPage.file_id == SubmissionFile.id)
        .where(
            SubmissionFile.file_checksum.in_(checksums),
            SubmissionPage.text_method == "LLM_VISION",
            SubmissionPage.vision_prompt_version == prompt_version,
        )
        .order_by(SubmissionPage.page_number.asc())
    )
    result = await db.execute(stmt)
    return [(cs, page) for cs, page in result.all() if cs is not None]
