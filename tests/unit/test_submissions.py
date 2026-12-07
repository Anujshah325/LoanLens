"""Unit tests for M04 submission intake and ingestion (P1-05). No database needed; the full
flows run against real Postgres in tests/integration/test_submissions_postgres.py."""

import hashlib
import io
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from pypdf import PdfWriter
from reportlab.pdfgen import canvas

from app.api.deps import get_current_reviewer
from app.core.config import settings
from app.core.database import get_db
from app.core.errors import StorageError
from app.core.storage import download_to, generate_presigned_upload, head_object, put_object
from app.domain.enums import ApplicationStatus, ReviewerRole
from app.domain.models import PresignedFileRequest
from app.main import app
from app.repositories.applications_repo import LoanApplication
from app.repositories.reviewers_repo import Reviewer
from app.services import ingestion_service as ing

# --- helpers -------------------------------------------------------------------------------


def _pdf_bytes(pages: int = 1, text: str = "Statement of account") -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i in range(pages):
        c.drawString(72, 720, f"{text} page {i + 1}")
        c.showPage()
    c.save()
    return buf.getvalue()


def _encrypted_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _write(tmp_path: Path, data: bytes, name: str = "f.pdf") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _check(path: Path, content_type: str = "application/pdf", **kw) -> ing.FileCheck:
    return ing.validate_file(
        path,
        content_type,
        max_bytes=kw.get("max_bytes", 10_000_000),
        max_pages=kw.get("max_pages", 300),
    )


# --- file validation -----------------------------------------------------------------------


def test_valid_pdf_has_checksum_and_page_count(tmp_path):
    data = _pdf_bytes(pages=3)
    result = _check(_write(tmp_path, data))
    assert result == ing.FileCheck(
        valid=True,
        failure_code=None,
        size_bytes=len(data),
        checksum=hashlib.sha256(data).hexdigest(),
        page_count=3,
    )


_PAYLOADS = {
    "zip": lambda: b"PK zip pretending to be a pdf",
    "truncated_pdf": lambda: b"%PDF-1.7 truncated garbage",
    "one_page": lambda: _pdf_bytes(),
    "encrypted": _encrypted_pdf,
    "two_pages": lambda: _pdf_bytes(pages=2),
}


@pytest.mark.parametrize(
    ("payload", "kwargs", "code"),
    [
        ("zip", {}, "ERR_FILE_INVALID"),
        ("truncated_pdf", {}, "ERR_FILE_INVALID"),
        ("one_page", {"max_bytes": 100}, "ERR_FILE_TOO_LARGE"),
        ("encrypted", {}, "ERR_FILE_ENCRYPTED"),
        ("two_pages", {"max_pages": 1}, "ERR_FILE_TOO_MANY_PAGES"),
    ],
)
def test_each_per_file_failure_code(tmp_path, payload, kwargs, code):
    data = _PAYLOADS[payload]()
    result = _check(_write(tmp_path, data), **kwargs)
    assert (result.valid, result.failure_code) == (False, code)
    assert result.checksum == hashlib.sha256(data).hexdigest()  # recorded even when invalid


def test_magic_bytes_are_checked_before_size(tmp_path):
    result = _check(_write(tmp_path, b"not a pdf at all" * 100), max_bytes=10)
    assert result.failure_code == "ERR_FILE_INVALID"


def test_corrupt_image_bytes_rejected(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    assert _check(_write(tmp_path, png, "f.png"), "image/png").failure_code == "ERR_FILE_INVALID"


def test_set_checksum_is_order_sensitive_and_deterministic():
    a, b = "a" * 64, "b" * 64
    assert ing.compute_set_checksum([a, b]) == hashlib.sha256(f"{a}\n{b}".encode()).hexdigest()
    assert ing.compute_set_checksum([a, b]) != ing.compute_set_checksum([b, a])


def test_failure_code_for_exhausted_retries():
    assert ing.failure_code_for(StorageError("down")) == "ERR_STORAGE_DOWNLOAD"
    assert ing.failure_code_for(RuntimeError("boom")) == "ERR_EXTRACTION_INTERNAL"


# --- storage helpers -----------------------------------------------------------------------


@patch("app.core.storage.s3_client")
def test_presigned_upload_pins_content_type_and_size(mock_s3):
    mock_s3.generate_presigned_post.return_value = {"url": "u", "fields": {}}
    generate_presigned_upload("k.pdf", content_type="application/pdf", max_bytes=99, expiration=60)
    kwargs = mock_s3.generate_presigned_post.call_args.kwargs
    assert kwargs["Fields"] == {"Content-Type": "application/pdf"}
    assert {"Content-Type": "application/pdf"} in kwargs["Conditions"]
    assert ["content-length-range", 1, 99] in kwargs["Conditions"]
    assert kwargs["ExpiresIn"] == 60


@patch("app.core.storage.s3_client")
def test_head_object_missing_vs_error(mock_s3):
    mock_s3.head_object.return_value = {"ContentLength": 12}
    assert head_object("k") == 12
    mock_s3.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    assert head_object("k") is None
    mock_s3.head_object.side_effect = ClientError({"Error": {"Code": "500"}}, "HeadObject")
    with pytest.raises(StorageError):
        head_object("k")


@patch("app.core.storage.s3_client")
def test_put_and_download_wrap_client_errors(mock_s3):
    err = ClientError({"Error": {"Code": "500"}}, "Op")
    mock_s3.upload_fileobj.side_effect = err
    mock_s3.download_file.side_effect = err
    with pytest.raises(StorageError):
        put_object("k", io.BytesIO(b"x"), "application/pdf")
    with pytest.raises(StorageError):
        download_to("k", "/nowhere")


# --- request model -------------------------------------------------------------------------


def test_presigned_request_rejects_unknown_label_and_extra_fields():
    ok = PresignedFileRequest(original_filename=" a.pdf ", content_type="application/pdf")
    assert ok.original_filename == "a.pdf" and ok.declared_doc_type is None
    with pytest.raises(ValidationError):
        PresignedFileRequest(
            original_filename="a.pdf", content_type="application/pdf", declared_doc_type="UNKNOWN"
        )
    with pytest.raises(ValidationError):
        PresignedFileRequest(original_filename="a.pdf", content_type="application/pdf", x=1)


# --- Celery task wrapper -------------------------------------------------------------------


def test_task_retries_with_backoff_then_marks_failed():
    from app.tasks import ingestion as task_mod

    task = task_mod.process_submission
    sub_id = str(uuid.uuid4())

    class _Retry(Exception):
        pass

    def fake_run_async(coro):
        coro.close()  # never awaited in this test
        raise StorageError("down")

    for attempt, countdown in enumerate(task_mod.RETRY_COUNTDOWNS):
        task.push_request(retries=attempt)
        try:
            with (
                patch.object(task_mod, "run_async", side_effect=fake_run_async),
                patch.object(task, "retry", side_effect=_Retry) as retry,
            ):
                with pytest.raises(_Retry):
                    task.run(sub_id)
            assert retry.call_args.kwargs["countdown"] == countdown
        finally:
            task.pop_request()

    seen: list[object] = []

    def final_run_async(coro):
        seen.append(coro)
        if len(seen) == 1:  # the ingestion attempt itself
            coro.close()
            raise StorageError("still down")
        return True  # mark_failed's (mocked) coroutine

    task.push_request(retries=len(task_mod.RETRY_COUNTDOWNS))
    try:
        with (
            patch.object(task_mod, "run_async", side_effect=final_run_async),
            patch.object(task_mod, "mark_failed", new=MagicMock(return_value="mark-coro")) as mark,
            patch.object(task, "retry") as retry,
        ):
            assert task.run(sub_id) == "failed:ERR_STORAGE_DOWNLOAD"
        retry.assert_not_called()
        assert mark.call_args.args[:2] == (uuid.UUID(sub_id), "ERR_STORAGE_DOWNLOAD")
        assert seen[1] == "mark-coro"
    finally:
        task.pop_request()


# --- HTTP guards ---------------------------------------------------------------------------


def _reviewer(role: ReviewerRole) -> Reviewer:
    return Reviewer(
        id=uuid.uuid4(),
        display_name="r",
        email="r@example.com",
        role=str(role),
        api_key_prefix="ll_test_pref",
        api_key_hash="0" * 64,
        is_active=True,
        created_at=datetime.now(UTC),
    )


def _app_row(created_by: uuid.UUID) -> LoanApplication:
    now = datetime.now(UTC)
    return LoanApplication(
        id=uuid.uuid4(),
        policy_profile_key="working_capital_small",
        status=str(ApplicationStatus.DRAFT),
        business_name="B",
        applicant_name="A",
        requested_amount=1,
        requested_tenure_months=12,
        declared_monthly_revenue=1,
        declared_existing_emi_total=0,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )


async def _client(reviewer: Reviewer):
    db = MagicMock()
    db.commit = AsyncMock()

    async def _db():
        yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_reviewer] = lambda: reviewer
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_underwriter_cannot_open_or_upload():
    try:
        async with await _client(_reviewer(ReviewerRole.UNDERWRITER)) as client:
            resp = await client.post(f"/api/v1/applications/{uuid.uuid4()}/submissions")
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "ERR_FORBIDDEN"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_unsupported_image_content_type_rejected():
    intake = _reviewer(ReviewerRole.INTAKE)
    app_row = _app_row(intake.id)
    try:
        with patch(
            "app.services.submission_service.get_application_by_id",
            AsyncMock(return_value=app_row),
        ):
            async with await _client(intake) as client:
                resp = await client.post(
                    f"/api/v1/applications/{app_row.id}/submissions/{uuid.uuid4()}"
                    "/files/presigned-url",
                    json={"original_filename": "scan.gif", "content_type": "image/gif"},
                )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "ERR_UNSUPPORTED_FILE_TYPE"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type"),
    [("scan.jpg", "image/jpeg"), ("scan.png", "image/png")],
)
async def test_jpeg_and_png_content_types_accepted(filename: str, content_type: str):
    from datetime import UTC, datetime

    from app.domain.enums import SubmissionStatus
    from app.repositories.submissions_repo import Submission

    intake = _reviewer(ReviewerRole.INTAKE)
    app_row = _app_row(intake.id)
    sub_row = Submission(
        id=uuid.uuid4(),
        application_id=app_row.id,
        version_no=1,
        status=str(SubmissionStatus.PENDING_UPLOAD),
        file_count=0,
        uploaded_by=intake.id,
        created_at=datetime.now(UTC),
    )
    try:
        with (
            patch(
                "app.services.submission_service.get_application_by_id",
                AsyncMock(return_value=app_row),
            ),
            patch(
                "app.services.submission_service.get_submission_for_update",
                AsyncMock(return_value=sub_row),
            ),
            patch(
                "app.services.submission_service.count_files_for_submission",
                AsyncMock(return_value=0),
            ),
            patch(
                "app.services.submission_service.get_max_file_index",
                AsyncMock(return_value=0),
            ),
            patch(
                "app.services.submission_service.insert_submission_file",
                AsyncMock(),
            ),
            patch(
                "app.services.submission_service.storage.generate_presigned_upload",
                return_value={"url": "http://localhost:9000/bucket", "fields": {"key": "k"}},
            ),
        ):
            async with await _client(intake) as client:
                resp = await client.post(
                    f"/api/v1/applications/{app_row.id}/submissions/{sub_row.id}"
                    "/files/presigned-url",
                    json={"original_filename": filename, "content_type": content_type},
                )
        assert resp.status_code == 201
        assert resp.json()["upload"]["fields"]["key"] == "k"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_local_upload_is_404_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_LOCAL_UPLOAD", False)
    try:
        async with await _client(_reviewer(ReviewerRole.INTAKE)) as client:
            resp = await client.post(
                f"/api/v1/applications/{uuid.uuid4()}/submissions/{uuid.uuid4()}/files/upload",
                files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
            )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "ERR_NOT_FOUND"
    finally:
        app.dependency_overrides.clear()
