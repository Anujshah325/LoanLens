"""
app/api/routers/submissions.py
------------------------------
Thin HTTP adapter for submission intake (M04, API_SPEC §2.3).
"""

import uuid

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.domain.enums import ReviewerRole
from app.domain.models import (
    PresignedFileRequest,
    SubmissionFileView,
    SubmissionOpenRequest,
    SubmissionView,
)
from app.repositories.reviewers_repo import Reviewer
from app.services import submission_service

router = APIRouter(prefix="/applications/{application_id}/submissions", tags=["submissions"])

_INTAKE_OR_ADMIN = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.INTAKE))
_ANY_ROLE = Depends(
    require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER, ReviewerRole.INTAKE)
)


@router.post("", status_code=201, response_model=SubmissionView)
@limiter.limit(settings.RATE_LIMIT_UPLOAD)
async def open_submission(
    request: Request,
    application_id: uuid.UUID,
    body: SubmissionOpenRequest | None = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Open a new submission version (optionally carrying files forward from an earlier one)."""
    return await submission_service.open_submission(
        db,
        application_id=application_id,
        reviewer=reviewer,
        carry_forward_from_submission_id=(
            body.carry_forward_from_submission_id if body is not None else None
        ),
    )


@router.post("/{submission_id}/files/presigned-url", status_code=201)
@limiter.limit(settings.RATE_LIMIT_UPLOAD)
async def create_presigned_url(
    request: Request,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    body: PresignedFileRequest,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Register one file and get a presigned POST for uploading it straight to storage."""
    return await submission_service.create_presigned_upload(
        db,
        application_id=application_id,
        submission_id=submission_id,
        reviewer=reviewer,
        original_filename=body.original_filename,
        content_type=body.content_type,
        declared_doc_type=body.declared_doc_type,
    )


@router.post(
    "/{submission_id}/files/upload", status_code=201, response_model=SubmissionFileView
)
@limiter.limit(settings.RATE_LIMIT_UPLOAD)
async def upload_file(
    request: Request,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    file: UploadFile = File(...),  # noqa: B008
    declared_doc_type: str | None = Form(None),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Dev only (ENABLE_LOCAL_UPLOAD=true; otherwise 404): upload one file directly."""
    return await submission_service.upload_file_direct(
        db,
        application_id=application_id,
        submission_id=submission_id,
        reviewer=reviewer,
        fileobj=file.file,
        size_bytes=file.size,
        original_filename=file.filename,
        content_type=file.content_type or "",
        declared_doc_type=declared_doc_type or None,
    )


@router.delete("/{submission_id}/files/{file_id}", status_code=204)
@limiter.limit(settings.RATE_LIMIT_UPLOAD)
async def delete_file(
    request: Request,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    file_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Unlink a file from an open submission (storage objects are never deleted)."""
    await submission_service.remove_file(
        db,
        application_id=application_id,
        submission_id=submission_id,
        file_id=file_id,
        reviewer=reviewer,
    )
    return Response(status_code=204)


@router.post("/{submission_id}/complete", status_code=202)
@limiter.limit(settings.RATE_LIMIT_COMPLETE)
async def complete_submission(
    request: Request,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Finish uploading: verify files, supersede older versions, start ingestion."""
    return await submission_service.complete_submission(
        db, application_id=application_id, submission_id=submission_id, reviewer=reviewer
    )


@router.get("", response_model=list[SubmissionView])
@limiter.limit(settings.RATE_LIMIT_READ)
async def list_submissions(
    request: Request,
    application_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _ANY_ROLE,
):
    """All submission versions of an application, newest first."""
    return await submission_service.list_submissions(
        db, application_id=application_id, reviewer=reviewer
    )


@router.get("/{submission_id}", response_model=SubmissionView)
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_submission(
    request: Request,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _ANY_ROLE,
):
    """One submission version with its files."""
    return await submission_service.get_submission(
        db, application_id=application_id, submission_id=submission_id, reviewer=reviewer
    )
