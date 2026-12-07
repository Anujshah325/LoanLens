"""
app/services/ingestion_service.py
---------------------------------
M04 §4.2 ingestion pipeline for one submission: download each file, validate it, checksum
and number its pages, then hand the valid files to the document pipeline (M05 split/verify +
M06 extraction; `app.services.document_pipeline.SplitterPipeline`), mark PROCESSED and enqueue
analysis (M12).

The Celery entry point (`app/tasks/ingestion.py`) is a thin wrapper around `ingest_submission`.

Idempotency: the run exits quietly unless the submission is RECEIVED or PROCESSING, re-checks
for SUPERSEDED before every stage, and a re-run rewrites the same file rows. Temp files are
always deleted.
"""

import asyncio
import hashlib
import logging
import shutil
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import storage
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.errors import StorageError
from app.core.task_names import ANALYSIS_TASK
from app.domain.enums import (
    ApplicationStatus,
    AuditEventType,
    SubmissionFileStatus,
    SubmissionStatus,
)
from app.repositories.applications_repo import get_application_by_id_for_update
from app.repositories.submissions_repo import (
    Submission,
    get_submission_by_id,
    get_submission_for_update,
    list_files_for_submission,
)
from app.services.application_service import ALLOWED_TRANSITIONS, transition
from app.services.audit_service import Actor, append_event
from app.services.webhooks import enqueue_status_webhook
from app.splitter.types import LocalSubmissionFile

__all__ = ["LocalSubmissionFile", "PipelineResult", "ingest_submission", "mark_failed"]

logger = logging.getLogger(__name__)

ACTOR = Actor.system("ingestion")
_CHUNK = 1024 * 1024

# Per-file failure codes (API_SPEC §3): the file is skipped, the rest continue.
ERR_FILE_INVALID = "ERR_FILE_INVALID"
ERR_FILE_ENCRYPTED = "ERR_FILE_ENCRYPTED"
ERR_FILE_TOO_LARGE = "ERR_FILE_TOO_LARGE"
ERR_FILE_TOO_MANY_PAGES = "ERR_FILE_TOO_MANY_PAGES"
ERR_IMAGE_TOO_SMALL = "ERR_IMAGE_TOO_SMALL"
# Per-submission failure codes: the submission and the application become FAILED.
ERR_NO_VALID_FILES = "ERR_NO_VALID_FILES"
ERR_NO_READABLE_TEXT = "ERR_NO_READABLE_TEXT"
ERR_SUBMISSION_TOO_MANY_PAGES = "ERR_SUBMISSION_TOO_MANY_PAGES"
ERR_STORAGE_DOWNLOAD = "ERR_STORAGE_DOWNLOAD"
ERR_EXTRACTION_INTERNAL = "ERR_EXTRACTION_INTERNAL"

_MAGIC: dict[str, tuple[bytes, ...]] = {
    "application/pdf": (b"%PDF-",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG",),
}
_EXT = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}


# --- per-file validation (pure apart from reading the local file) --------------------------


@dataclass(frozen=True)
class FileCheck:
    """Outcome of validating one downloaded file."""

    valid: bool
    failure_code: str | None
    size_bytes: int
    checksum: str
    page_count: int | None


def sha256_file(path: Path) -> str:
    """SHA-256 of a file, streamed in 1 MB blocks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _pdf_page_count(path: Path) -> tuple[str | None, int | None]:
    """(failure_code, page_count) for a PDF: encrypted → ERR_FILE_ENCRYPTED, unreadable →
    ERR_FILE_INVALID. Opened with pdfplumber because that is what M05 reads it with."""
    import pdfplumber
    from pypdf import PdfReader

    try:
        if PdfReader(str(path), strict=False).is_encrypted:
            return ERR_FILE_ENCRYPTED, None
    except Exception:
        return ERR_FILE_INVALID, None
    try:
        with pdfplumber.open(str(path)) as pdf:
            pages = len(pdf.pages)
    except Exception:
        return ERR_FILE_INVALID, None
    if pages < 1:
        return ERR_FILE_INVALID, None
    return None, pages


def _image_dimensions(path: Path) -> tuple[str | None, tuple[int, int] | None]:
    """Verify image readability via Pillow and return EXIF-normalised `(width, height)`."""
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            transposed = ImageOps.exif_transpose(img)
            return None, transposed.size
    except Exception:
        return ERR_FILE_INVALID, None


def validate_file(
    path: Path,
    content_type: str,
    *,
    max_bytes: int,
    max_pages: int,
    min_image_side_px: int | None = None,
) -> FileCheck:
    """Validate one file (first failure wins, M04 §4.2 step 3a) and checksum it."""
    size = path.stat().st_size
    checksum = sha256_file(path)
    min_side = settings.IMAGE_MIN_SIDE_PX if min_image_side_px is None else min_image_side_px

    def invalid(code: str, pages: int | None = None) -> FileCheck:
        return FileCheck(False, code, size, checksum, pages)

    with path.open("rb") as fh:
        head = fh.read(8)
    if not any(head.startswith(m) for m in _MAGIC.get(content_type, ())):
        return invalid(ERR_FILE_INVALID)
    if size > max_bytes:
        return invalid(ERR_FILE_TOO_LARGE)
    if content_type in ("image/jpeg", "image/png"):
        err_code, dims = _image_dimensions(path)
        if err_code is not None or dims is None:
            return invalid(ERR_FILE_INVALID)
        if min(dims[0], dims[1]) < min_side:
            return invalid(ERR_IMAGE_TOO_SMALL)
        return FileCheck(True, None, size, checksum, 1)
    if content_type != "application/pdf":
        return invalid(ERR_FILE_INVALID)
    code, pages = _pdf_page_count(path)
    if code is not None:
        return invalid(code)
    assert pages is not None
    if pages > max_pages:
        return invalid(ERR_FILE_TOO_MANY_PAGES, pages)
    return FileCheck(True, None, size, checksum, pages)


def compute_set_checksum(checksums: list[str]) -> str:
    """Checksum of the whole set: SHA-256 of the VALID files' checksums in file_index order."""
    return hashlib.sha256("\n".join(checksums).encode("utf-8")).hexdigest()


# --- document pipeline seam (M05 + M06) -----------------------------------------------------


@dataclass
class PipelineResult:
    """What the document pipeline reports back. `readable_pages=None` means "not measured"."""

    manifest: dict[str, Any] | None = None
    extraction_status_by_document: dict[str, str] = field(default_factory=dict)
    readable_pages: int | None = None


class DocumentPipeline(Protocol):
    """M05 read_pages + split_and_verify, then M06 extract, persisted in `db` (not committed;
    the ingestion service commits together with the PROCESSED status)."""

    async def run(
        self,
        db: AsyncSession,
        *,
        submission_id: uuid.UUID,
        application_id: uuid.UUID,
        files: list[LocalSubmissionFile],
    ) -> PipelineResult: ...


class StubDocumentPipeline:
    """Persists nothing. Kept for tests that only exercise the intake/validation stages."""

    async def run(
        self,
        db: AsyncSession,
        *,
        submission_id: uuid.UUID,
        application_id: uuid.UUID,
        files: list[LocalSubmissionFile],
    ) -> PipelineResult:
        return PipelineResult(manifest=None, extraction_status_by_document={})


# --- orchestration -------------------------------------------------------------------------


@dataclass(frozen=True)
class _FileSnapshot:
    id: uuid.UUID
    file_index: int
    storage_key: str
    content_type: str
    declared_doc_type: str | None


def enqueue_analysis(submission_id: uuid.UUID) -> None:
    """Dispatch the analysis workflow by name (registered by the worker from P1-11)."""
    from app.worker import celery_app

    celery_app.send_task(ANALYSIS_TASK, args=[str(submission_id)])


SessionFactory = async_sessionmaker[AsyncSession] | Callable[[], Any]


async def _lock(db: AsyncSession, submission_id: uuid.UUID) -> tuple[Submission | None, Any]:
    """Lock application then submission (same order as the API) and return both."""
    sub = await get_submission_by_id(db, submission_id)
    if sub is None:
        return None, None
    app_row = await get_application_by_id_for_update(db, sub.application_id)
    sub = await get_submission_for_update(db, submission_id)
    return sub, app_row


async def _fail(db: AsyncSession, sub: Submission, app_row: Any, code: str, message: str) -> None:
    """Mark the submission FAILED, audit it and move the application to FAILED. Commits."""
    sub.status = str(SubmissionStatus.FAILED)
    sub.failure_code = code
    sub.failure_message = message
    await append_event(
        db,
        event_type=AuditEventType.SUBMISSION_FAILED,
        actor=ACTOR,
        application_id=sub.application_id,
        payload={"submission_id": str(sub.id), "failure_code": code},
    )
    transitioned = False
    if app_row is not None and ApplicationStatus.FAILED in ALLOWED_TRANSITIONS.get(
        ApplicationStatus(app_row.status), set()
    ):
        app_row = await transition(
            db, sub.application_id, ApplicationStatus.FAILED, actor=ACTOR, reason=code
        )
        transitioned = True
    await db.commit()
    if transitioned and app_row is not None:
        enqueue_status_webhook(
            application_id=sub.application_id,
            external_ref=app_row.external_ref,
            status=str(ApplicationStatus.FAILED),
            risk_tier=None,
        )
    logger.warning(
        "Submission %s failed: %s (%s)",
        sub.id,
        code,
        message,
        extra={"submission_id": str(sub.id), "application_id": str(sub.application_id)},
    )


async def _status(session_factory: SessionFactory, submission_id: uuid.UUID) -> str | None:
    async with session_factory() as db:
        sub = await get_submission_by_id(db, submission_id)
        return sub.status if sub is not None else None


async def ingest_submission(
    submission_id: uuid.UUID,
    *,
    session_factory: SessionFactory = AsyncSessionLocal,
    pipeline: DocumentPipeline | None = None,
    temp_root: Path | None = None,
    on_processed: Callable[[uuid.UUID], None] | Callable[[uuid.UUID], Awaitable[None]] = (
        enqueue_analysis
    ),
) -> str:
    """Run ingestion for one submission. Returns a short outcome string for logs/tests:
    'processed', 'failed:<code>', 'skipped:<status>' or 'superseded'.

    Unexpected exceptions propagate (the Celery task retries them, then calls `mark_failed`).
    """
    if pipeline is None:
        from app.services.document_pipeline import SplitterPipeline  # avoids an import cycle

        pipeline = SplitterPipeline()
    processing = str(SubmissionStatus.PROCESSING)

    # 1–2. Claim the submission and move the application into PROCESSING.
    async with session_factory() as db:
        sub, app_row = await _lock(db, submission_id)
        if sub is None:
            logger.warning("Ingestion: submission %s not found", submission_id)
            return "skipped:missing"
        if sub.status not in (str(SubmissionStatus.RECEIVED), processing):
            return f"skipped:{sub.status}"
        if app_row.status == str(ApplicationStatus.SUBMITTED):
            await transition(
                db,
                sub.application_id,
                ApplicationStatus.PROCESSING,
                actor=ACTOR,
                reason="ingestion_started",
            )
        elif app_row.status != str(ApplicationStatus.PROCESSING):
            logger.warning(
                "Ingestion: application %s is %s; not ingesting submission %s",
                app_row.id,
                app_row.status,
                sub.id,
            )
            return f"skipped:application_{app_row.status}"
        sub.status = processing
        application_id = sub.application_id
        snapshots = [
            _FileSnapshot(f.id, f.file_index, f.storage_key, f.content_type, f.declared_doc_type)
            for f in await list_files_for_submission(db, submission_id)
        ]
        await db.commit()

    run_name = f"ingest_{submission_id}_{uuid.uuid4().hex[:8]}"
    run_dir = Path(temp_root or settings.WORKER_TEMP_DIR) / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        # 3. Download and validate each file (no DB transaction open meanwhile).
        if await _status(session_factory, submission_id) != processing:
            return "superseded"
        checks: dict[uuid.UUID, FileCheck] = {}
        paths: dict[uuid.UUID, Path] = {}
        for snap in snapshots:
            path = run_dir / f"{snap.id}.{_EXT.get(snap.content_type, 'bin')}"
            await asyncio.to_thread(storage.download_to, snap.storage_key, str(path))
            checks[snap.id] = await asyncio.to_thread(
                validate_file,
                path,
                snap.content_type,
                max_bytes=settings.MAX_FILE_BYTES,
                max_pages=settings.MAX_FILE_PAGES,
            )
            paths[snap.id] = path

        # 4–5. Record file results, page numbering and the set checksum.
        local_files: list[LocalSubmissionFile] = []
        async with session_factory() as db:
            sub, app_row = await _lock(db, submission_id)
            if sub is None or sub.status != processing:
                return "superseded"
            rows = {f.id: f for f in await list_files_for_submission(db, submission_id)}
            next_page = 1
            valid_checksums: list[str] = []
            invalid_files: list[dict[str, str]] = []
            for snap in snapshots:  # file_index order
                row, check = rows.get(snap.id), checks[snap.id]
                if row is None:
                    continue
                row.file_size_bytes = check.size_bytes
                row.file_checksum = check.checksum
                row.page_count = check.page_count
                if check.valid:
                    assert check.page_count is not None
                    row.status = str(SubmissionFileStatus.VALID)
                    row.failure_code = None
                    row.first_page_number = next_page
                    local_files.append(
                        LocalSubmissionFile(
                            file_id=snap.id,
                            file_index=snap.file_index,
                            path=paths[snap.id],
                            content_type=snap.content_type,
                            declared_doc_type=snap.declared_doc_type,
                            file_checksum=check.checksum,
                            first_page_number=next_page,
                            page_count=check.page_count,
                        )
                    )
                    next_page += check.page_count
                    valid_checksums.append(check.checksum)
                else:
                    row.status = str(SubmissionFileStatus.INVALID)
                    row.failure_code = check.failure_code
                    row.first_page_number = None
                    invalid_files.append(
                        {"file_id": str(snap.id), "failure_code": str(check.failure_code)}
                    )

            total_pages = next_page - 1
            if not local_files:
                await _fail(db, sub, app_row, ERR_NO_VALID_FILES, "Every file failed validation.")
                return f"failed:{ERR_NO_VALID_FILES}"
            if total_pages > settings.MAX_SUBMISSION_PAGES:
                await _fail(
                    db,
                    sub,
                    app_row,
                    ERR_SUBMISSION_TOO_MANY_PAGES,
                    f"{total_pages} pages exceed the limit of {settings.MAX_SUBMISSION_PAGES}.",
                )
                return f"failed:{ERR_SUBMISSION_TOO_MANY_PAGES}"

            set_checksum = compute_set_checksum(valid_checksums)
            already_recorded = sub.set_checksum == set_checksum
            sub.set_checksum = set_checksum
            sub.page_count = total_pages
            sub.file_count = len(rows)
            if not already_recorded:  # a retry of the same bytes does not repeat the event
                await append_event(
                    db,
                    event_type=AuditEventType.SUBMISSION_RECEIVED,
                    actor=ACTOR,
                    application_id=application_id,
                    payload={
                        "submission_id": str(sub.id),
                        "version_no": sub.version_no,
                        "set_checksum": set_checksum,
                        "carried_forward_from": (
                            str(sub.carried_forward_from) if sub.carried_forward_from else None
                        ),
                        "files": [
                            {
                                "file_id": str(snap.id),
                                "file_index": snap.file_index,
                                "content_type": snap.content_type,
                                "declared_doc_type": snap.declared_doc_type,
                                "status": rows[snap.id].status,
                                "failure_code": rows[snap.id].failure_code,
                                "file_checksum": checks[snap.id].checksum,
                                "page_count": checks[snap.id].page_count,
                            }
                            for snap in snapshots
                            if snap.id in rows
                        ],
                    },
                )
            await db.commit()

        # 6–7. Split/verify (M05) and extract (M06); persisted with the PROCESSED status.
        if await _status(session_factory, submission_id) != processing:
            return "superseded"
        async with session_factory() as db:
            result = await pipeline.run(
                db, submission_id=submission_id, application_id=application_id, files=local_files
            )
            sub, app_row = await _lock(db, submission_id)
            if sub is None or sub.status != processing:
                await db.rollback()
                return "superseded"
            if result.readable_pages == 0:
                await db.rollback()
                sub, app_row = await _lock(db, submission_id)
                await _fail(
                    db, sub, app_row, ERR_NO_READABLE_TEXT, "No page contained readable text."
                )
                return f"failed:{ERR_NO_READABLE_TEXT}"

            # 8. Done.
            sub.status = str(SubmissionStatus.PROCESSED)
            sub.processed_at = datetime.now(UTC)
            await append_event(
                db,
                event_type=AuditEventType.SUBMISSION_PROCESSED,
                actor=ACTOR,
                application_id=application_id,
                payload={
                    "submission_id": str(sub.id),
                    "manifest": result.manifest,
                    "extraction_status_by_document": result.extraction_status_by_document,
                    "invalid_files": invalid_files,
                },
            )
            await db.commit()
    finally:
        # 10. Temp files never outlive the run.
        shutil.rmtree(run_dir, ignore_errors=True)

    # 9. Hand over to the analysis workflow (after commit).
    try:
        outcome = on_processed(submission_id)
        if asyncio.iscoroutine(outcome):
            await outcome
    except Exception:
        logger.exception(
            "Submission %s processed but analysis could not be enqueued.",
            submission_id,
            extra={"submission_id": str(submission_id)},
        )
    return "processed"


async def mark_failed(
    submission_id: uuid.UUID,
    code: str,
    message: str,
    *,
    session_factory: SessionFactory = AsyncSessionLocal,
) -> bool:
    """Final failure after retries are exhausted. No-op unless still RECEIVED/PROCESSING."""
    async with session_factory() as db:
        sub, app_row = await _lock(db, submission_id)
        if sub is None or sub.status not in (
            str(SubmissionStatus.RECEIVED),
            str(SubmissionStatus.PROCESSING),
        ):
            return False
        await _fail(db, sub, app_row, code, message)
        return True


def failure_code_for(exc: BaseException) -> str:
    """Submission failure code for an exception that exhausted its retries."""
    return ERR_STORAGE_DOWNLOAD if isinstance(exc, StorageError) else ERR_EXTRACTION_INTERNAL
