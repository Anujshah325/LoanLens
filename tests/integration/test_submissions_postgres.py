"""
Real PostgreSQL tests for M04 submission intake + ingestion (P1-05).
Object storage is an in-memory fake; PDFs come from the M16 synthetic generator.
Skipped unless TEST_DATABASE_URL is set (same setup as test_applications_postgres.py).
"""

import asyncio
import hashlib
import io
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pdfplumber
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from botocore.exceptions import ClientError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.errors import (
    ApplicationImmutableError,
    InvalidStateError,
    NoFilesError,
    StorageError,
    TooManyFilesError,
    UploadNotFoundError,
)
from app.domain.enums import (
    AnalysisRunStatus,
    ApplicationStatus,
    AuditEventType,
    ReviewerRole,
    SubmissionFileStatus,
    SubmissionStatus,
)
from app.domain.models import LoanApplicationCreate
from app.repositories.analysis_repo import AnalysisRun
from app.repositories.applications_repo import LoanApplication
from app.repositories.audit_repo import AuditEvent
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import Submission, SubmissionFile
from app.services import ingestion_service, submission_service
from app.services.application_service import create_application, retry_application, transition
from app.services.audit_service import Actor, verify_events_chain
from app.services.policy_service import get_active_profile, load_profiles_from_dir, sync_profiles
from app.services.reviewer_service import generate_api_key
from synth.generate import generate_dataset

TEST_DB_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]
PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"
PDF = "application/pdf"


# --- fixtures ------------------------------------------------------------------------------


class FakeS3:
    """Just enough of the boto3 S3 client for app.core.storage."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_downloads = False

    def generate_presigned_post(self, Bucket, Key, Fields, Conditions, ExpiresIn):  # noqa: N803
        return {"url": f"http://fake-s3/{Bucket}", "fields": {"key": Key, **Fields}}

    def head_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def upload_fileobj(self, fileobj, Bucket, Key, ExtraArgs=None):  # noqa: N803
        self.objects[Key] = fileobj.read()

    def download_file(self, Bucket, Key, Filename):  # noqa: N803
        if self.fail_downloads or Key not in self.objects:
            raise ClientError({"Error": {"Code": "500"}}, "GetObject")
        Path(Filename).write_bytes(self.objects[Key])


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr("app.core.storage.s3_client", fake)
    return fake


@pytest.fixture
def enqueued(monkeypatch):
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(submission_service, "enqueue_ingestion", calls.append)
    monkeypatch.setattr(
        "app.services.application_service.enqueue_submission_processing", calls.append
    )
    return calls


@pytest.fixture(scope="module")
def synth_case(tmp_path_factory) -> dict[str, bytes]:
    out = tmp_path_factory.mktemp("synth")
    dataset = generate_dataset(seed=7, count=1, name="p105", out_dir=out)
    files = dataset / "case_0001_files"
    return {
        "combined": (dataset / "case_0001.pdf").read_bytes(),
        "bank": (files / "bank_statement.pdf").read_bytes(),
        "form": (files / "application_form.pdf").read_bytes(),
    }


def _pages(data: bytes) -> int:
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return len(pdf.pages)


@pytest_asyncio.fixture
async def session_factory():
    assert TEST_DB_URL is not None
    sync_url = TEST_DB_URL.replace("postgresql+psycopg://", "postgresql://")
    db_name = sync_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if "test" not in db_name.lower():
        pytest.fail(f"Refusing to reset non-test database '{db_name}'.")
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", sync_url)
    url = (
        TEST_DB_URL
        if TEST_DB_URL.startswith("postgresql+psycopg://")
        else TEST_DB_URL.replace("postgresql://", "postgresql+psycopg://")
    )
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(cfg, "head")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        await sync_profiles(db, load_profiles_from_dir(PROFILES_DIR))
    try:
        yield factory
    finally:
        await engine.dispose()


async def _reviewer(factory, role: ReviewerRole = ReviewerRole.INTAKE) -> Reviewer:
    _, prefix, key_hash = generate_api_key()
    rev = Reviewer(
        id=uuid.uuid4(),
        display_name=f"{role} user",
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        role=str(role),
        api_key_prefix=prefix,
        api_key_hash=key_hash,
        is_active=True,
        created_at=datetime.now(UTC),
    )
    async with factory() as db:
        db.add(rev)
        await db.commit()
    return rev


async def _application(factory, reviewer: Reviewer) -> uuid.UUID:
    async with factory() as db:
        view = await create_application(
            db,
            reviewer=reviewer,
            data=LoanApplicationCreate(
                policy_profile_key="working_capital_small",
                business_name="Sample Traders",
                applicant_name="Ravi",
                requested_amount="500000.00",
                requested_tenure_months=12,
                declared_monthly_revenue="300000.00",
            ),
        )
    return view.id


async def _add_file(factory, s3: FakeS3, app_id, sub_id, rev, data: bytes | None, label=None):
    """Presign one file and (unless data is None) 'upload' it as a client would."""
    async with factory() as db:
        res = await submission_service.create_presigned_upload(
            db,
            application_id=app_id,
            submission_id=sub_id,
            reviewer=rev,
            original_filename="doc.pdf",
            content_type=PDF,
            declared_doc_type=label,
        )
    if data is not None:
        s3.objects[res["upload"]["fields"]["key"]] = data
    return uuid.UUID(res["file_id"])


async def _open(factory, app_id, rev, carry=None):
    async with factory() as db:
        return await submission_service.open_submission(
            db, application_id=app_id, reviewer=rev, carry_forward_from_submission_id=carry
        )


async def _complete(factory, app_id, sub_id, rev):
    async with factory() as db:
        return await submission_service.complete_submission(
            db, application_id=app_id, submission_id=sub_id, reviewer=rev
        )


async def _ingest(factory, sub_id, tmp_path, processed: list | None = None):
    return await ingestion_service.ingest_submission(
        sub_id,
        session_factory=factory,
        temp_root=tmp_path,
        on_processed=(processed.append if processed is not None else (lambda _id: None)),
    )


async def _state(factory, app_id, sub_id):
    async with factory() as db:
        app_row = await db.get(LoanApplication, app_id)
        sub = await db.get(Submission, sub_id)
        files = (
            await db.execute(
                select(SubmissionFile)
                .where(SubmissionFile.submission_id == sub_id)
                .order_by(SubmissionFile.file_index)
            )
        ).scalars().all()
        return app_row, sub, list(files)


async def _events(factory, app_id) -> list[AuditEvent]:
    async with factory() as db:
        rows = await db.execute(
            select(AuditEvent).where(AuditEvent.application_id == app_id).order_by(AuditEvent.seq)
        )
        return list(rows.scalars().all())


# --- tests ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_combined_pdf_end_to_end(session_factory, s3, enqueued, synth_case, tmp_path):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    assert sub.version_no == 1 and sub.status == SubmissionStatus.PENDING_UPLOAD
    file_id = await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["combined"])

    assert await _complete(session_factory, app_id, sub.id, rev) == {
        "submission_id": str(sub.id),
        "status": "RECEIVED",
    }
    assert enqueued == [sub.id]
    app_row, sub_row, files = await _state(session_factory, app_id, sub.id)
    assert app_row.status == ApplicationStatus.SUBMITTED
    assert app_row.submitted_at is not None
    assert sub_row.status == SubmissionStatus.RECEIVED
    assert files[0].file_size_bytes == len(synth_case["combined"])

    processed: list[uuid.UUID] = []
    assert await _ingest(session_factory, sub.id, tmp_path, processed) == "processed"
    assert processed == [sub.id]

    app_row, sub_row, files = await _state(session_factory, app_id, sub.id)
    pages = _pages(synth_case["combined"])
    checksum = hashlib.sha256(synth_case["combined"]).hexdigest()
    assert app_row.status == ApplicationStatus.PROCESSING
    assert sub_row.status == SubmissionStatus.PROCESSED and sub_row.processed_at
    assert sub_row.page_count == pages
    assert sub_row.set_checksum == hashlib.sha256(checksum.encode()).hexdigest()
    f = files[0]
    assert (f.id, f.status, f.file_checksum) == (file_id, SubmissionFileStatus.VALID, checksum)
    assert (f.page_count, f.first_page_number, f.declared_doc_type) == (pages, 1, None)
    assert list(tmp_path.iterdir()) == []  # temp files removed

    types = [e.event_type for e in await _events(session_factory, app_id)]
    assert types == ["APPLICATION_CREATED", "SUBMISSION_RECEIVED", "SUBMISSION_PROCESSED"]
    async with session_factory() as db:
        assert (await verify_events_chain(db))["chain_intact"] is True


@pytest.mark.asyncio
async def test_one_by_one_and_mixed_with_invalid_file(
    session_factory, s3, enqueued, synth_case, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    form = await _add_file(
        session_factory, s3, app_id, sub.id, rev, synth_case["form"], "APPLICATION_FORM"
    )
    bank = await _add_file(
        session_factory, s3, app_id, sub.id, rev, synth_case["bank"], "BANK_STATEMENT"
    )
    junk = await _add_file(session_factory, s3, app_id, sub.id, rev, b"not a pdf", "KYC")
    combined = await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["combined"])
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"

    _, sub_row, files = await _state(session_factory, app_id, sub.id)
    by_id = {f.id: f for f in files}
    assert [f.file_index for f in files] == [1, 2, 3, 4]
    form_pages, bank_pages = _pages(synth_case["form"]), _pages(synth_case["bank"])
    assert by_id[form].first_page_number == 1
    assert by_id[bank].first_page_number == form_pages + 1
    assert by_id[bank].declared_doc_type == "BANK_STATEMENT"
    assert by_id[junk].status == SubmissionFileStatus.INVALID
    assert by_id[junk].failure_code == "ERR_FILE_INVALID"
    assert by_id[junk].first_page_number is None
    # Numbering skips the invalid file: the combined PDF continues straight after the bank file.
    assert by_id[combined].first_page_number == form_pages + bank_pages + 1
    assert sub_row.page_count == form_pages + bank_pages + _pages(synth_case["combined"])

    processed_event = (await _events(session_factory, app_id))[-1]
    assert processed_event.event_type == AuditEventType.SUBMISSION_PROCESSED
    assert processed_event.payload["invalid_files"] == [
        {"file_id": str(junk), "failure_code": "ERR_FILE_INVALID"}
    ]


@pytest.mark.asyncio
async def test_complete_errors_delete_file_and_limits(
    session_factory, s3, enqueued, synth_case, monkeypatch
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)

    with pytest.raises(NoFilesError):
        await _complete(session_factory, app_id, sub.id, rev)
    with pytest.raises(InvalidStateError):  # only one open submission per application
        await _open(session_factory, app_id, rev)

    good = await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["bank"])
    never_uploaded = await _add_file(session_factory, s3, app_id, sub.id, rev, None)
    with pytest.raises(UploadNotFoundError) as exc:
        await _complete(session_factory, app_id, sub.id, rev)
    assert exc.value.details == {"missing_file_ids": [str(never_uploaded)]}

    monkeypatch.setattr(settings, "MAX_FILES_PER_SUBMISSION", 2)
    with pytest.raises(TooManyFilesError):
        await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["bank"])

    async with session_factory() as db:
        await submission_service.remove_file(
            db, application_id=app_id, submission_id=sub.id, file_id=never_uploaded, reviewer=rev
        )
    await _complete(session_factory, app_id, sub.id, rev)
    _, sub_row, files = await _state(session_factory, app_id, sub.id)
    assert [f.id for f in files] == [good] and sub_row.file_count == 1
    # Idempotent: completing again just reports the current status, no second enqueue.
    assert (await _complete(session_factory, app_id, sub.id, rev))["status"] == "RECEIVED"
    assert enqueued == [sub.id]
    with pytest.raises(InvalidStateError):  # files are frozen once complete
        await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["bank"])


@pytest.mark.asyncio
async def test_carry_forward_supersedes_previous_version_and_active_run(
    session_factory, s3, enqueued, synth_case, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    v1 = await _open(session_factory, app_id, rev)
    bank = await _add_file(
        session_factory, s3, app_id, v1.id, rev, synth_case["bank"], "BANK_STATEMENT"
    )
    junk = await _add_file(session_factory, s3, app_id, v1.id, rev, b"junk")
    await _complete(session_factory, app_id, v1.id, rev)
    assert await _ingest(session_factory, v1.id, tmp_path) == "processed"

    # Pretend analysis ran and the case is waiting for the underwriter.
    run_id = uuid.uuid4()
    async with session_factory() as db:
        profile_row, _ = await get_active_profile(db, "working_capital_small")
        db.add(
            AnalysisRun(
                id=run_id,
                application_id=app_id,
                submission_id=v1.id,
                thread_id=str(run_id),
                status=str(AnalysisRunStatus.AWAITING_DECISION),
                policy_profile_id=profile_row.id,
                prompt_versions={},
                risk_tier=2,
                started_at=datetime.now(UTC),
            )
        )
        await transition(
            db, app_id, ApplicationStatus.IN_REVIEW, actor=Actor.system("test"), reason="t"
        )
        await db.commit()

    # Borrower adds the missing application form without re-uploading the bank statement.
    v2 = await _open(session_factory, app_id, rev, carry=v1.id)
    assert v2.version_no == 2 and v2.carried_forward_from == v1.id
    assert [f.carried_from_file_id for f in v2.files] == [bank]  # INVALID junk not carried
    carried = v2.files[0]
    form = await _add_file(
        session_factory, s3, app_id, v2.id, rev, synth_case["form"], "APPLICATION_FORM"
    )
    await _complete(session_factory, app_id, v2.id, rev)

    app_row, v1_row, _ = await _state(session_factory, app_id, v1.id)
    assert app_row.status == ApplicationStatus.PROCESSING
    assert v1_row.status == SubmissionStatus.SUPERSEDED and v1_row.superseded_at
    async with session_factory() as db:
        run = await db.get(AnalysisRun, run_id)
        assert run.status == AnalysisRunStatus.SUPERSEDED
        v1_files = (
            await db.execute(select(SubmissionFile).where(SubmissionFile.id == bank))
        ).scalar_one()

    assert await _ingest(session_factory, v2.id, tmp_path) == "processed"
    _, v2_row, v2_files = await _state(session_factory, app_id, v2.id)
    by_id = {f.id: f for f in v2_files}
    assert by_id[carried.id].storage_key == v1_files.storage_key
    assert by_id[carried.id].file_checksum == v1_files.file_checksum
    assert by_id[carried.id].status == SubmissionFileStatus.VALID
    assert by_id[form].first_page_number == _pages(synth_case["bank"]) + 1
    assert junk not in by_id

    events = await _events(session_factory, app_id)
    superseded = [e for e in events if e.event_type == "SUBMISSION_SUPERSEDED"]
    assert [e.payload["submission_id"] for e in superseded] == [str(v1.id)]
    assert superseded[0].payload["superseded_by"] == str(v2.id)
    run_events = [e for e in events if e.event_type == "ANALYSIS_SUPERSEDED"]
    assert run_events[0].analysis_run_id == run_id
    async with session_factory() as db:
        assert (await verify_events_chain(db))["chain_intact"] is True


@pytest.mark.asyncio
async def test_superseded_submission_task_stops_and_reruns_are_idempotent(
    session_factory, s3, enqueued, synth_case, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    v1 = await _open(session_factory, app_id, rev)
    await _add_file(session_factory, s3, app_id, v1.id, rev, synth_case["bank"])
    await _complete(session_factory, app_id, v1.id, rev)
    # A newer version completes before v1's ingestion task ever runs.
    v2 = await _open(session_factory, app_id, rev, carry=None)
    await _add_file(session_factory, s3, app_id, v2.id, rev, synth_case["combined"])
    await _complete(session_factory, app_id, v2.id, rev)
    assert await _ingest(session_factory, v1.id, tmp_path) == "skipped:SUPERSEDED"

    assert await _ingest(session_factory, v2.id, tmp_path) == "processed"
    _, _, first_files = await _state(session_factory, app_id, v2.id)
    assert await _ingest(session_factory, v2.id, tmp_path) == "skipped:PROCESSED"

    # A worker that died mid-run leaves the submission PROCESSING; a re-run must converge.
    async with session_factory() as db:
        sub = await db.get(Submission, v2.id)
        sub.status = str(SubmissionStatus.PROCESSING)
        await db.commit()
    assert await _ingest(session_factory, v2.id, tmp_path) == "processed"
    _, _, second_files = await _state(session_factory, app_id, v2.id)
    def snapshot(files):
        return [(f.id, f.status, f.file_checksum, f.page_count, f.first_page_number) for f in files]

    assert snapshot(first_files) == snapshot(second_files)
    received = [
        e for e in await _events(session_factory, app_id) if e.event_type == "SUBMISSION_RECEIVED"
    ]
    assert len(received) == 1  # same bytes → the event is not repeated
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_all_files_invalid_fails_then_retry_recovers(
    session_factory, s3, enqueued, synth_case, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    file_id = await _add_file(session_factory, s3, app_id, sub.id, rev, b"%PDF-1.4 broken")
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path) == "failed:ERR_NO_VALID_FILES"

    app_row, sub_row, files = await _state(session_factory, app_id, sub.id)
    assert app_row.status == ApplicationStatus.FAILED
    assert (sub_row.status, sub_row.failure_code) == ("FAILED", "ERR_NO_VALID_FILES")
    assert files[0].failure_code == "ERR_FILE_INVALID"
    failed = (await _events(session_factory, app_id))[-1]
    assert failed.event_type == "SUBMISSION_FAILED"
    assert failed.payload == {"submission_id": str(sub.id), "failure_code": "ERR_NO_VALID_FILES"}

    # The object is fixed in storage (e.g. re-uploaded) and an operator retries.
    async with session_factory() as db:
        key = (await db.get(SubmissionFile, file_id)).storage_key
    s3.objects[key] = synth_case["bank"]
    async with session_factory() as db:
        res = await retry_application(db, application_id=app_id, reviewer=rev)
    assert res["submission_id"] == str(sub.id)
    _, sub_row, _ = await _state(session_factory, app_id, sub.id)
    assert sub_row.status == SubmissionStatus.RECEIVED and sub_row.failure_code is None
    assert enqueued[-1] == sub.id
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"
    app_row, _, files = await _state(session_factory, app_id, sub.id)
    assert app_row.status == ApplicationStatus.PROCESSING
    assert files[0].status == SubmissionFileStatus.VALID and files[0].failure_code is None


@pytest.mark.asyncio
async def test_submission_page_limit_and_storage_failure(
    session_factory, s3, enqueued, synth_case, tmp_path, monkeypatch
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["combined"])
    await _complete(session_factory, app_id, sub.id, rev)

    s3.fail_downloads = True
    with pytest.raises(StorageError):
        await _ingest(session_factory, sub.id, tmp_path)
    assert list(tmp_path.iterdir()) == []
    # What the Celery task does once retries are exhausted:
    code = ingestion_service.failure_code_for(StorageError("x"))
    assert await ingestion_service.mark_failed(
        sub.id, code, "download failed", session_factory=session_factory
    )
    app_row, sub_row, _ = await _state(session_factory, app_id, sub.id)
    assert (sub_row.failure_code, app_row.status) == ("ERR_STORAGE_DOWNLOAD", "FAILED")
    assert not await ingestion_service.mark_failed(
        sub.id, code, "again", session_factory=session_factory
    )

    s3.fail_downloads = False
    async with session_factory() as db:
        await retry_application(db, application_id=app_id, reviewer=rev)
    monkeypatch.setattr(settings, "MAX_SUBMISSION_PAGES", 1)
    assert (
        await _ingest(session_factory, sub.id, tmp_path) == "failed:ERR_SUBMISSION_TOO_MANY_PAGES"
    )


@pytest.mark.asyncio
async def test_terminal_application_is_immutable_and_visibility(
    session_factory, s3, enqueued, synth_case
):
    rev = await _reviewer(session_factory)
    other_intake = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)

    from app.core.errors import NotFoundError

    with pytest.raises(NotFoundError):  # INTAKE users only see their own applications
        await _open(session_factory, app_id, other_intake)
    async with session_factory() as db:
        with pytest.raises(NotFoundError):
            await submission_service.get_submission(
                db, application_id=app_id, submission_id=sub.id, reviewer=other_intake
            )

    async with session_factory() as db:
        app_row = await db.get(LoanApplication, app_id)
        app_row.status = str(ApplicationStatus.REJECTED)  # test shortcut to a terminal state
        await db.commit()
    with pytest.raises(ApplicationImmutableError):
        await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["bank"])
    with pytest.raises(ApplicationImmutableError):
        await _open(session_factory, app_id, rev)


@pytest.mark.asyncio
async def test_concurrent_opens_create_exactly_one_submission(session_factory, s3, enqueued):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    results = await asyncio.gather(
        *(_open(session_factory, app_id, rev) for _ in range(5)), return_exceptions=True
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(ok) == 1 and ok[0].version_no == 1
    assert all(isinstance(e, InvalidStateError) for e in errors)


@pytest.mark.asyncio
async def test_local_upload_streams_to_storage(
    session_factory, s3, enqueued, synth_case, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "ENABLE_LOCAL_UPLOAD", True)
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    async with session_factory() as db:
        view = await submission_service.upload_file_direct(
            db,
            application_id=app_id,
            submission_id=sub.id,
            reviewer=rev,
            fileobj=io.BytesIO(synth_case["bank"]),
            size_bytes=len(synth_case["bank"]),
            original_filename="bank.pdf",
            content_type=PDF,
            declared_doc_type="BANK_STATEMENT",
        )
    assert view.status == SubmissionFileStatus.UPLOADED
    assert view.file_size_bytes == len(synth_case["bank"])
    assert s3.objects[f"submissions/{app_id}/files/{view.id}.pdf"] == synth_case["bank"]
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"
