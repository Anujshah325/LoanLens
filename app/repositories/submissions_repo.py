"""
app/repositories/submissions_repo.py
------------------------------------
SQL-only repositories and ORM models for `submissions` and `submission_files` (M04).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

_DOC_TYPES_SQL = (
    "'BANK_STATEMENT', 'GST_RETURN', 'ITR', 'FINANCIAL_STATEMENT', "
    "'BUREAU_REPORT', 'KYC', 'LOAN_STATEMENT', 'APPLICATION_FORM', 'OTHER', 'UNKNOWN'"
)


class Submission(Base):
    """One version of a borrower's uploaded document set."""

    __tablename__ = "submissions"
    __table_args__ = (
        UniqueConstraint("application_id", "version_no", name="uq_submissions_app_version"),
        CheckConstraint(
            "status IN ('PENDING_UPLOAD', 'RECEIVED', 'PROCESSING', 'PROCESSED', "
            "'FAILED', 'SUPERSEDED')",
            name="ck_submissions_status",
        ),
        Index("ix_submissions_application_id", "application_id"),
        Index("ix_submissions_carried_forward_from", "carried_forward_from"),
        Index("ix_submissions_uploaded_by", "uploaded_by"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("loan_applications.id", ondelete="RESTRICT"),
        nullable=False,
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    carried_forward_from: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submissions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    set_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    failure_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reviewers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SubmissionFile(Base):
    """One uploaded PDF or image file inside a Submission."""

    __tablename__ = "submission_files"
    __table_args__ = (
        UniqueConstraint("submission_id", "file_index", name="uq_submission_files_sub_idx"),
        CheckConstraint(
            f"declared_doc_type IS NULL OR declared_doc_type IN ({_DOC_TYPES_SQL})",
            name="ck_submission_files_declared_doc_type",
        ),
        CheckConstraint(
            "status IN ('PENDING_UPLOAD', 'UPLOADED', 'VALID', 'INVALID')",
            name="ck_submission_files_status",
        ),
        Index("ix_submission_files_submission_id", "submission_id"),
        Index("ix_submission_files_carried_from_file_id", "carried_from_file_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    submission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submissions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    file_index: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str | None] = mapped_column(String(300), nullable=True)
    content_type: Mapped[str] = mapped_column(String(50), nullable=False)
    declared_doc_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    file_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    file_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    carried_from_file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submission_files.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


async def insert_submission(db: AsyncSession, sub: Submission) -> Submission:
    """Insert a Submission into the session and flush."""
    db.add(sub)
    await db.flush()
    return sub


async def get_submission_by_id(
    db: AsyncSession, submission_id: uuid.UUID
) -> Submission | None:
    """Fetch a submission by UUID."""
    stmt = select(Submission).where(Submission.id == submission_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def list_submissions_for_application(
    db: AsyncSession, application_id: uuid.UUID
) -> list[Submission]:
    """List all submission versions for an application ordered by version_no DESC."""
    stmt = (
        select(Submission)
        .where(Submission.application_id == application_id)
        .order_by(Submission.version_no.desc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_max_submission_version(
    db: AsyncSession, application_id: uuid.UUID
) -> int:
    """Return the highest version_no for an application (0 if none)."""
    stmt = select(func.max(Submission.version_no)).where(
        Submission.application_id == application_id
    )
    result = await db.execute(stmt)
    return int(result.scalar_one() or 0)


async def insert_submission_file(
    db: AsyncSession, file_row: SubmissionFile
) -> SubmissionFile:
    """Insert a SubmissionFile into the session and flush."""
    db.add(file_row)
    await db.flush()
    return file_row


async def list_files_for_submission(
    db: AsyncSession, submission_id: uuid.UUID
) -> list[SubmissionFile]:
    """List files in a submission ordered by file_index ASC."""
    stmt = (
        select(SubmissionFile)
        .where(SubmissionFile.submission_id == submission_id)
        .order_by(SubmissionFile.file_index.asc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_submission_for_update(
    db: AsyncSession, submission_id: uuid.UUID
) -> Submission | None:
    """Fetch a submission with a row lock (SELECT ... FOR UPDATE)."""
    stmt = (
        select(Submission)
        .where(Submission.id == submission_id)
        .with_for_update()
        .execution_options(populate_existing=True)  # refresh a stale identity-map instance
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_open_submission(
    db: AsyncSession, application_id: uuid.UUID
) -> Submission | None:
    """Return the application's PENDING_UPLOAD submission, if any (at most one)."""
    stmt = select(Submission).where(
        Submission.application_id == application_id,
        Submission.status == "PENDING_UPLOAD",
    )
    result = await db.execute(stmt)
    return result.scalars().first()


async def list_supersedable_submissions(
    db: AsyncSession, application_id: uuid.UUID, *, newer_than_version: int
) -> list[Submission]:
    """Older versions that are not yet SUPERSEDED (and not the open upload), locked."""
    stmt = (
        select(Submission)
        .where(
            Submission.application_id == application_id,
            Submission.version_no < newer_than_version,
            Submission.status.not_in(("SUPERSEDED", "PENDING_UPLOAD")),
        )
        .order_by(Submission.version_no.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_submission_file(
    db: AsyncSession, submission_id: uuid.UUID, file_id: uuid.UUID
) -> SubmissionFile | None:
    """Fetch one file of a submission."""
    stmt = select(SubmissionFile).where(
        SubmissionFile.submission_id == submission_id,
        SubmissionFile.id == file_id,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_max_file_index(db: AsyncSession, submission_id: uuid.UUID) -> int:
    """Highest file_index in a submission (0 if empty)."""
    stmt = select(func.max(SubmissionFile.file_index)).where(
        SubmissionFile.submission_id == submission_id
    )
    result = await db.execute(stmt)
    return int(result.scalar_one() or 0)


async def count_files_for_submission(db: AsyncSession, submission_id: uuid.UUID) -> int:
    """Number of files currently linked to a submission."""
    stmt = select(func.count()).select_from(SubmissionFile).where(
        SubmissionFile.submission_id == submission_id
    )
    result = await db.execute(stmt)
    return int(result.scalar_one())


async def delete_submission_file(db: AsyncSession, file_id: uuid.UUID) -> None:
    """Unlink a file row from an OPEN submission. The storage object is never touched (R-19)."""
    await db.execute(delete(SubmissionFile).where(SubmissionFile.id == file_id))
    await db.flush()
