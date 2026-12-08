"""
app/services/submission_service.py
----------------------------------
M04 Submission intake: open a submission version, add files (presigned or dev upload),
unlink files while open, carry files forward, and complete (D-013, D-014, D-031).

Blocking boto3 calls run in a worker thread (CODING_STANDARDS §5); the database row locks are
only taken after storage has been checked, so no lock is held across network calls.
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime
from typing import BinaryIO

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import storage
from app.core.config import settings
from app.core.errors import (
    ApplicationImmutableError,
    InvalidStateError,
    NoFilesError,
    NotFoundError,
    TooManyFilesError,
    UnsupportedFileTypeError,
    UploadNotFoundError,
    ValidationFailedError,
)
from app.core.task_names import INGESTION_TASK
from app.domain.enums import (
    AnalysisRunStatus,
    ApplicationStatus,
    AuditEventType,
    DocumentType,
    SubmissionFileStatus,
    SubmissionStatus,
)
from app.domain.models import SubmissionFileView, SubmissionView
from app.repositories.analysis_repo import list_active_runs_for_application
from app.repositories.applications_repo import (
    LoanApplication,
    get_application_by_id,
    get_application_by_id_for_update,
)
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import (
    Submission,
    SubmissionFile,
    count_files_for_submission,
    delete_submission_file,
    get_max_file_index,
    get_max_submission_version,
    get_open_submission,
    get_submission_by_id,
    get_submission_file,
    get_submission_for_update,
    insert_submission,
    insert_submission_file,
    list_files_for_submission,
    list_submissions_for_application,
    list_supersedable_submissions,
)
from app.services.application_service import _check_visibility, transition
from app.services.audit_service import Actor, append_event

logger = logging.getLogger(__name__)


_EXTENSIONS: dict[str, str] = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
}
SUPPORTED_CONTENT_TYPES: frozenset[str] = frozenset({"application/pdf", "image/jpeg", "image/png"})

_TERMINAL_APP_STATUSES = frozenset(
    {str(ApplicationStatus.REFERRED_FOR_SANCTION), str(ApplicationStatus.REJECTED)}
)
# Application status → status after a submission completes (M04 §4.1 step 3, M03 §4.3).
# SUBMITTED stays SUBMITTED: the ingestion task moves it to PROCESSING when it starts.
_STATUS_ON_COMPLETE: dict[str, ApplicationStatus | None] = {
    str(ApplicationStatus.DRAFT): ApplicationStatus.SUBMITTED,
    str(ApplicationStatus.SUBMITTED): None,
    str(ApplicationStatus.PROCESSING): ApplicationStatus.PROCESSING,
    str(ApplicationStatus.IN_REVIEW): ApplicationStatus.PROCESSING,
    str(ApplicationStatus.FAILED): ApplicationStatus.PROCESSING,
}


# --- helpers -------------------------------------------------------------------------------


def _file_view(row: SubmissionFile) -> SubmissionFileView:
    return SubmissionFileView.model_validate(row)


def _submission_view(sub: Submission, files: list[SubmissionFile]) -> SubmissionView:
    view = SubmissionView.model_validate(sub)
    view.files = [_file_view(f) for f in files]
    return view


def _ensure_not_terminal(app_row: LoanApplication) -> None:
    if app_row.status in _TERMINAL_APP_STATUSES:
        raise ApplicationImmutableError(
            f"Application is {app_row.status}; submissions are no longer allowed. "
            "Create a new application.",
            details={"current_status": app_row.status},
        )


def _ensure_open(sub: Submission) -> None:
    if sub.status != str(SubmissionStatus.PENDING_UPLOAD):
        raise InvalidStateError(
            f"Submission is {sub.status}; files can only change while it is PENDING_UPLOAD.",
            details={"current_status": sub.status},
        )


def _validate_content_type(content_type: str) -> str:
    normalized = content_type.strip().lower()
    if normalized not in SUPPORTED_CONTENT_TYPES:
        raise UnsupportedFileTypeError(
            f"Content type '{content_type}' is not accepted.",
            details={
                "content_type": content_type,
                "supported": sorted(SUPPORTED_CONTENT_TYPES),
            },
        )
    return normalized


def _validate_declared_type(declared: DocumentType | str | None) -> str | None:
    if declared is None:
        return None
    try:
        value = DocumentType(declared)
    except ValueError as exc:
        raise ValidationFailedError(
            f"Unknown declared_doc_type '{declared}'.",
            details={"field": "declared_doc_type"},
        ) from exc
    if value == DocumentType.UNKNOWN:
        raise ValidationFailedError(
            "declared_doc_type cannot be UNKNOWN; omit it instead.",
            details={"field": "declared_doc_type"},
        )
    return str(value)


def _storage_key(application_id: uuid.UUID, file_id: uuid.UUID, content_type: str) -> str:
    return f"submissions/{application_id}/files/{file_id}.{_EXTENSIONS[content_type]}"


async def _load_visible_application(
    db: AsyncSession, application_id: uuid.UUID, reviewer: Reviewer
) -> LoanApplication:
    return _check_visibility(await get_application_by_id(db, application_id), reviewer)


async def _load_submission(
    db: AsyncSession,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Submission:
    loader = get_submission_for_update if for_update else get_submission_by_id
    sub = await loader(db, submission_id)
    if sub is None or sub.application_id != application_id:
        raise NotFoundError("Submission not found.")
    return sub


async def _new_file_row(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    sub: Submission,
    original_filename: str | None,
    content_type: str,
    declared_doc_type: str | None,
    status: SubmissionFileStatus,
) -> SubmissionFile:
    """Insert the next file of a locked, open submission (caller holds the row lock)."""
    current = await count_files_for_submission(db, sub.id)
    if current >= settings.MAX_FILES_PER_SUBMISSION:
        raise TooManyFilesError(
            f"A submission can contain at most {settings.MAX_FILES_PER_SUBMISSION} files.",
            details={"max_files": settings.MAX_FILES_PER_SUBMISSION},
        )
    file_id = uuid.uuid4()
    row = SubmissionFile(
        id=file_id,
        submission_id=sub.id,
        file_index=await get_max_file_index(db, sub.id) + 1,
        storage_key=_storage_key(application_id, file_id, content_type),
        original_filename=original_filename,
        content_type=content_type,
        declared_doc_type=declared_doc_type,
        status=str(status),
        created_at=datetime.now(UTC),
    )
    await insert_submission_file(db, row)
    sub.file_count = current + 1
    return row


# --- step 1: open --------------------------------------------------------------------------


async def open_submission(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    carry_forward_from_submission_id: uuid.UUID | None = None,
) -> SubmissionView:
    """Open a new PENDING_UPLOAD version, optionally copying in the VALID files of an earlier
    version by reference (no re-upload; D-031)."""
    _check_visibility(await get_application_by_id(db, application_id), reviewer)
    # Lock the application so two concurrent opens cannot both pass the "one open" check
    # or pick the same version number.
    app_row = await get_application_by_id_for_update(db, application_id)
    if app_row is None:  # deleted between the two reads; cannot happen in practice
        raise NotFoundError("Application not found.")
    _ensure_not_terminal(app_row)

    existing_open = await get_open_submission(db, application_id)
    if existing_open is not None:
        raise InvalidStateError(
            "This application already has an open submission; complete it or add files to it.",
            details={"open_submission_id": str(existing_open.id)},
        )

    source: Submission | None = None
    if carry_forward_from_submission_id is not None:
        source = await get_submission_by_id(db, carry_forward_from_submission_id)
        if source is None or source.application_id != application_id:
            raise NotFoundError(
                "Submission to carry forward from not found.",
                details={"carry_forward_from_submission_id": str(carry_forward_from_submission_id)},
            )

    now = datetime.now(UTC)
    sub = Submission(
        id=uuid.uuid4(),
        application_id=application_id,
        version_no=await get_max_submission_version(db, application_id) + 1,
        status=str(SubmissionStatus.PENDING_UPLOAD),
        carried_forward_from=source.id if source is not None else None,
        file_count=0,
        uploaded_by=reviewer.id,
        created_at=now,
    )
    await insert_submission(db, sub)

    files: list[SubmissionFile] = []
    if source is not None:
        source_files = [
            f
            for f in await list_files_for_submission(db, source.id)
            if f.status == str(SubmissionFileStatus.VALID)
        ]
        for index, src in enumerate(source_files, start=1):
            row = SubmissionFile(
                id=uuid.uuid4(),
                submission_id=sub.id,
                file_index=index,
                storage_key=src.storage_key,
                original_filename=src.original_filename,
                content_type=src.content_type,
                declared_doc_type=src.declared_doc_type,
                # Re-validated during ingestion like any other file.
                status=str(SubmissionFileStatus.UPLOADED),
                file_size_bytes=src.file_size_bytes,
                file_checksum=src.file_checksum,
                carried_from_file_id=src.id,
                created_at=now,
            )
            await insert_submission_file(db, row)
            files.append(row)
        sub.file_count = len(files)

    await db.commit()
    logger.info(
        "Submission %s v%s opened for application %s (%d carried file(s))",
        sub.id,
        sub.version_no,
        application_id,
        len(files),
        extra={"application_id": str(application_id), "submission_id": str(sub.id)},
    )
    return _submission_view(sub, files)


# --- step 2: add / remove files ------------------------------------------------------------


async def create_presigned_upload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    reviewer: Reviewer,
    original_filename: str,
    content_type: str,
    declared_doc_type: DocumentType | str | None,
) -> dict:
    """Register one file and return a presigned POST that only accepts that file."""
    app_row = await _load_visible_application(db, application_id, reviewer)
    _ensure_not_terminal(app_row)
    normalized_ct = _validate_content_type(content_type)
    declared = _validate_declared_type(declared_doc_type)

    sub = await _load_submission(db, application_id, submission_id, for_update=True)
    _ensure_open(sub)
    row = await _new_file_row(
        db,
        application_id=application_id,
        sub=sub,
        original_filename=clean_upload_filename(original_filename),
        content_type=normalized_ct,
        declared_doc_type=declared,
        status=SubmissionFileStatus.PENDING_UPLOAD,
    )
    file_id, file_index, key = row.id, row.file_index, row.storage_key
    await db.commit()

    # Signing is local (no network), but boto3 is synchronous; keep it off the event loop.
    upload = await asyncio.to_thread(
        storage.generate_presigned_upload,
        key,
        content_type=normalized_ct,
        max_bytes=settings.MAX_FILE_BYTES,
        expiration=settings.PRESIGNED_URL_EXPIRY_SECONDS,
    )
    return {
        "file_id": str(file_id),
        "file_index": file_index,
        "upload": upload,
        "expires_in_seconds": settings.PRESIGNED_URL_EXPIRY_SECONDS,
        "max_bytes": settings.MAX_FILE_BYTES,
    }


async def upload_file_direct(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    reviewer: Reviewer,
    fileobj: BinaryIO,
    size_bytes: int | None,
    original_filename: str | None,
    content_type: str,
    declared_doc_type: DocumentType | str | None,
) -> SubmissionFileView:
    """Dev-only (ENABLE_LOCAL_UPLOAD): stream a multipart file to object storage, so any worker
    can read it, and register it as UPLOADED."""
    if not settings.ENABLE_LOCAL_UPLOAD:
        raise NotFoundError("Not found.")
    app_row = await _load_visible_application(db, application_id, reviewer)
    _ensure_not_terminal(app_row)
    normalized_ct = _validate_content_type(content_type)
    declared = _validate_declared_type(declared_doc_type)
    if size_bytes is not None and size_bytes > settings.MAX_FILE_BYTES:
        raise ValidationFailedError(
            f"File is larger than {settings.MAX_FILE_BYTES} bytes.",
            details={"field": "file", "max_bytes": settings.MAX_FILE_BYTES},
        )
    if size_bytes == 0:
        raise ValidationFailedError("File is empty.", details={"field": "file"})

    # Reserve the row first (gives the key), upload, then mark it UPLOADED. If the upload
    # fails the row stays PENDING_UPLOAD and complete() reports it, like an unused presign.
    sub = await _load_submission(db, application_id, submission_id, for_update=True)
    _ensure_open(sub)
    row = await _new_file_row(
        db,
        application_id=application_id,
        sub=sub,
        original_filename=original_filename,
        content_type=normalized_ct,
        declared_doc_type=declared,
        status=SubmissionFileStatus.PENDING_UPLOAD,
    )
    file_id, key = row.id, row.storage_key
    await db.commit()

    await asyncio.to_thread(storage.put_object, key, fileobj, normalized_ct)
    stored_size = await asyncio.to_thread(storage.head_object, key)

    sub = await _load_submission(db, application_id, submission_id, for_update=True)
    row = await get_submission_file(db, submission_id, file_id)
    if row is None or sub.status != str(SubmissionStatus.PENDING_UPLOAD):
        # Deleted or completed concurrently; the object stays in storage (R-19).
        raise InvalidStateError(
            "The submission changed while the file was uploading; please retry.",
            details={"file_id": str(file_id)},
        )
    if stored_size is not None:
        row.status = str(SubmissionFileStatus.UPLOADED)
        row.file_size_bytes = stored_size
    await db.commit()
    return _file_view(row)


def clean_upload_filename(name: str | None) -> str | None:
    """Browser-supplied multipart filename made safe to store (it is display text only;
    storage keys are UUIDs): drop any client path (e.g. a Windows fakepath prefix), control
    characters and surrounding spaces, and cut to the 300-character column."""
    if not name:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ch.isprintable()).strip()
    return base[:300] or None


async def remove_file(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    file_id: uuid.UUID,
    reviewer: Reviewer,
) -> None:
    """Unlink a file from an open submission (e.g. to replace a wrong document). The storage
    object is never deleted (R-19); a carried-forward file is simply not copied any more."""
    app_row = await _load_visible_application(db, application_id, reviewer)
    _ensure_not_terminal(app_row)
    sub = await _load_submission(db, application_id, submission_id, for_update=True)
    _ensure_open(sub)
    row = await get_submission_file(db, submission_id, file_id)
    if row is None:
        raise NotFoundError("File not found.")
    await delete_submission_file(db, row.id)
    sub.file_count = await count_files_for_submission(db, sub.id)
    await db.commit()


# --- step 3: complete ----------------------------------------------------------------------


def enqueue_ingestion(submission_id: uuid.UUID) -> None:
    """Dispatch the Celery ingestion task (by name, so the API never imports worker code)."""
    from app.worker import celery_app

    celery_app.send_task(INGESTION_TASK, args=[str(submission_id)])


async def _supersede_older(
    db: AsyncSession, *, app_row: LoanApplication, sub: Submission, actor: Actor
) -> None:
    """Mark older versions and any active analysis run SUPERSEDED (D-013, D-014)."""
    now = datetime.now(UTC)
    for old in await list_supersedable_submissions(
        db, app_row.id, newer_than_version=sub.version_no
    ):
        previous = old.status
        old.status = str(SubmissionStatus.SUPERSEDED)
        old.superseded_at = now
        await append_event(
            db,
            event_type=AuditEventType.SUBMISSION_SUPERSEDED,
            actor=actor,
            application_id=app_row.id,
            payload={
                "submission_id": str(old.id),
                "superseded_by": str(sub.id),
                "previous_status": previous,
            },
        )
    for run in await list_active_runs_for_application(db, app_row.id):
        previous = run.status
        run.status = str(AnalysisRunStatus.SUPERSEDED)
        run.completed_at = now
        await append_event(
            db,
            event_type=AuditEventType.ANALYSIS_SUPERSEDED,
            actor=actor,
            application_id=app_row.id,
            analysis_run_id=run.id,
            payload={
                "analysis_run_id": str(run.id),
                "superseded_by_submission_id": str(sub.id),
                "previous_status": previous,
            },
        )


async def complete_submission(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    reviewer: Reviewer,
) -> dict[str, str]:
    """Verify every file is in storage, mark RECEIVED, supersede older work, move the
    application forward and enqueue ingestion. Idempotent once RECEIVED or later."""
    app_row = await _load_visible_application(db, application_id, reviewer)
    sub = await _load_submission(db, application_id, submission_id)
    if sub.status != str(SubmissionStatus.PENDING_UPLOAD):
        return {"submission_id": str(sub.id), "status": sub.status}
    _ensure_not_terminal(app_row)

    files = await list_files_for_submission(db, submission_id)
    if not files:
        raise NoFilesError("The submission has no files.")

    # Storage checks happen before any row lock (no lock held across network calls).
    # Carried-forward files were verified when their original submission was ingested.
    to_check = [(f.id, f.storage_key) for f in files if f.carried_from_file_id is None]
    sizes: dict[uuid.UUID, int | None] = {}
    for file_id, key in to_check:
        sizes[file_id] = await asyncio.to_thread(storage.head_object, key)
    missing = sorted(str(fid) for fid, size in sizes.items() if size is None)
    if missing:
        raise UploadNotFoundError(
            f"{len(missing)} file(s) were not found in storage.",
            details={"missing_file_ids": missing},
        )

    # Now lock: application first, then submission (same order as open/transition).
    app_row = await get_application_by_id_for_update(db, application_id)
    if app_row is None:
        raise NotFoundError("Application not found.")
    _ensure_not_terminal(app_row)
    sub = await _load_submission(db, application_id, submission_id, for_update=True)
    if sub.status != str(SubmissionStatus.PENDING_UPLOAD):
        return {"submission_id": str(sub.id), "status": sub.status}  # lost a race: idempotent
    files = await list_files_for_submission(db, submission_id)
    if {f.id for f in files if f.carried_from_file_id is None} != set(sizes):
        raise InvalidStateError(
            "The submission's files changed while completing; please retry.",
            details={"submission_id": str(sub.id)},
        )
    if not files:
        raise NoFilesError("The submission has no files.")

    now = datetime.now(UTC)
    actor = Actor.reviewer(reviewer.id)
    for f in files:
        if f.id in sizes:
            f.file_size_bytes = sizes[f.id]
        f.status = str(SubmissionFileStatus.UPLOADED)
    sub.status = str(SubmissionStatus.RECEIVED)
    sub.received_at = now
    sub.file_count = len(files)

    await _supersede_older(db, app_row=app_row, sub=sub, actor=actor)

    target = _STATUS_ON_COMPLETE.get(app_row.status)
    if target is not None:
        await transition(
            db,
            application_id,
            target,
            actor=actor,
            reason=f"submission_v{sub.version_no}_completed",
        )
    await db.commit()

    try:
        enqueue_ingestion(sub.id)
    except Exception:
        # The submission is RECEIVED and committed; the broker is the only thing missing.
        logger.exception(
            "Failed to enqueue ingestion for submission %s; it stays RECEIVED until re-enqueued.",
            sub.id,
            extra={"submission_id": str(sub.id)},
        )
    return {"submission_id": str(sub.id), "status": str(SubmissionStatus.RECEIVED)}


# --- reads ---------------------------------------------------------------------------------


async def list_submissions(
    db: AsyncSession, *, application_id: uuid.UUID, reviewer: Reviewer
) -> list[SubmissionView]:
    """All versions, newest first, each with its files."""
    await _load_visible_application(db, application_id, reviewer)
    subs = await list_submissions_for_application(db, application_id)
    return [_submission_view(s, await list_files_for_submission(db, s.id)) for s in subs]


async def get_submission(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    reviewer: Reviewer,
) -> SubmissionView:
    """One submission version with its files."""
    await _load_visible_application(db, application_id, reviewer)
    sub = await _load_submission(db, application_id, submission_id)
    return _submission_view(sub, await list_files_for_submission(db, sub.id))
