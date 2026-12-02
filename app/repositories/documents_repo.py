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
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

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
