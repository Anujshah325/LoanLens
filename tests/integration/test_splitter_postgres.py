# Fixtures are imported from test_submissions_postgres; ruff reports their use as redefinition.
# ruff: noqa: F811
"""
Real PostgreSQL tests for M05 persistence through ingestion (P1-06): pages and documents are
written, the manifest lands in the audit trail, re-runs converge, duplicates and unreadable
submissions are handled. Skipped unless TEST_DATABASE_URL is set.
"""

import io
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from reportlab.pdfgen import canvas
from sqlalchemy import select

from app.domain.enums import ApplicationStatus
from app.repositories.documents_repo import Document, SubmissionPage
from app.repositories.submissions_repo import Submission
from app.repositories.transactions_repo import BankTransaction
from app.services import ingestion_service
from app.services.audit_service import verify_events_chain
from app.services.document_pipeline import SplitterPipeline
from app.splitter.grouping import document_id_for
from tests.integration.test_submissions_postgres import (  # noqa: F401  (fixtures)
    TEST_DB_URL,
    _add_file,
    _application,
    _complete,
    _events,
    _open,
    _pages,
    _reviewer,
    _state,
    enqueued,
    s3,
    session_factory,
    synth_case,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]


class OtherLLM:
    """Deterministic LLM stub: every unclear page is OTHER (0.90)."""

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages, config=None):
        from app.splitter.llm_fallback import LlmPageAnswer, LlmPageBatch

        numbers = [
            int(chunk.split('"', 1)[0])
            for chunk in messages[1][1].split('<untrusted_document page_number="')[1:]
        ]
        return LlmPageBatch(
            pages=[
                LlmPageAnswer(page_number=n, doc_type="OTHER", confidence="0.90") for n in numbers
            ]
        )


async def _ingest(factory, sub_id, tmp_path, llm=None):
    return await ingestion_service.ingest_submission(
        sub_id,
        session_factory=factory,
        temp_root=tmp_path,
        pipeline=SplitterPipeline(llm_factory=lambda: llm),
        on_processed=lambda _id: None,
    )


async def _split_rows(factory, sub_id):
    async with factory() as db:
        pages = (
            await db.execute(
                select(SubmissionPage)
                .where(SubmissionPage.submission_id == sub_id)
                .order_by(SubmissionPage.page_number)
            )
        ).scalars().all()
        docs = (
            await db.execute(
                select(Document)
                .where(Document.submission_id == sub_id)
                .order_by(Document.page_start)
            )
        ).scalars().all()
        return list(pages), list(docs)


def _blank_pdf(pages: int = 2) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for _ in range(pages):
        c.showPage()
    c.save()
    return buf.getvalue()


@pytest.mark.asyncio
async def test_combined_pdf_is_split_persisted_and_audited(
    session_factory, s3, enqueued, synth_case, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    file_id = await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["combined"])
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path, OtherLLM()) == "processed"

    pages, docs = await _split_rows(session_factory, sub.id)
    total = _pages(synth_case["combined"])
    assert [p.page_number for p in pages] == list(range(1, total + 1))
    assert all(p.file_id == file_id and p.document_id is not None for p in pages)
    assert {d.doc_type for d in docs} >= {"BANK_STATEMENT", "APPLICATION_FORM"}
    covered = sorted(n for d in docs for n in range(d.page_start, d.page_end + 1))
    assert covered == list(range(1, total + 1))  # every page in exactly one document
    for p in pages:
        doc = next(d for d in docs if d.id == p.document_id)
        assert doc.page_start <= p.page_number <= doc.page_end
        assert doc.doc_type == p.detected_type
    bank = next(d for d in docs if d.doc_type == "BANK_STATEMENT")
    assert bank.id == document_id_for((file_id, bank.page_start))
    assert bank.type_verified is None and bank.text_method == "PDF_TEXT"
    assert bank.extraction_status == "EXTRACTED"  # bank extractor since P1-07
    assert bank.extractor_version == "bank-1.0.0"
    form_doc = next(d for d in docs if d.doc_type == "APPLICATION_FORM")
    assert form_doc.extraction_status == "SKIPPED"
    assert form_doc.extraction_summary["reason"] == "no_extractor_yet"
    assert pages[bank.page_start - 1].method == "RULE"
    assert "statement_of_account" in pages[bank.page_start - 1].signals["matched"]
    assert "STATEMENT OF ACCOUNT" in pages[bank.page_start - 1].page_text

    processed = (await _events(session_factory, app_id))[-1]
    assert processed.event_type == "SUBMISSION_PROCESSED"
    manifest = processed.payload["manifest"]
    assert manifest["missing_required_documents"] == ["GST_RETURN", "ITR"]
    assert [e["document_id"] for e in manifest["entries"]] == [str(d.id) for d in docs]
    assert set(processed.payload["extraction_status_by_document"]) == {str(d.id) for d in docs}
    async with session_factory() as db:
        assert (await verify_events_chain(db))["chain_intact"] is True


@pytest.mark.asyncio
async def test_labelled_files_mismatch_and_duplicate(
    session_factory, s3, enqueued, synth_case, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    wrong = await _add_file(
        session_factory, s3, app_id, sub.id, rev, synth_case["bank"], "GST_RETURN"
    )
    form = await _add_file(
        session_factory, s3, app_id, sub.id, rev, synth_case["form"], "APPLICATION_FORM"
    )
    dup = await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["form"], "KYC")
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"

    pages, docs = await _split_rows(session_factory, sub.id)
    by_file = {d.file_id: d for d in docs}
    assert set(by_file) == {wrong, form}  # the duplicate file produced no document
    assert (by_file[wrong].doc_type, by_file[wrong].declared_doc_type) == (
        "BANK_STATEMENT",
        "GST_RETURN",
    )
    assert by_file[wrong].type_verified is False
    assert by_file[wrong].extraction_summary["mismatch"] == "WHOLE_FILE"
    assert by_file[form].type_verified is True
    dup_pages = [p for p in pages if p.file_id == dup]
    assert dup_pages and all(
        p.document_id is None and p.detected_type == "UNKNOWN" for p in dup_pages
    )
    manifest = (await _events(session_factory, app_id))[-1].payload["manifest"]
    assert manifest["duplicate_files"] == [
        {"file_id": str(dup), "duplicate_of_file_id": str(form)}
    ]


@pytest.mark.asyncio
async def test_rerun_converges_and_removes_stale_rows(
    session_factory, s3, enqueued, synth_case, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    await _add_file(session_factory, s3, app_id, sub.id, rev, synth_case["combined"])
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"
    first_pages, first_docs = await _split_rows(session_factory, sub.id)

    # Simulate a crashed earlier run that left rows this run will not produce.
    async with session_factory() as db:
        submission = await db.get(Submission, sub.id)
        submission.status = "PROCESSING"
        stale_id = uuid.uuid4()
        db.add(
            Document(
                id=stale_id,
                submission_id=sub.id,
                file_id=first_pages[0].file_id,
                doc_type="KYC",
                page_start=999,
                page_end=999,
                text_method="PDF_TEXT",
                confidence=Decimal("0.5"),
                extraction_status="PENDING",
                extraction_summary={},
                created_at=datetime.now(UTC),
            )
        )
        await db.flush()
        db.add(  # a transaction under the stale document: deleting it must respect the FK
            BankTransaction(
                id=uuid.uuid4(),
                document_id=stale_id,
                submission_id=sub.id,
                row_index=1,
                page_number=1,
                txn_date=datetime(2025, 1, 1).date(),
                narration="stale",
                direction="CREDIT",
                amount=Decimal("1.00"),
                rule_tags=[],
            )
        )
        await db.commit()

    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"
    second_pages, second_docs = await _split_rows(session_factory, sub.id)

    def page_snapshot(rows):
        return [(p.id, p.page_number, p.detected_type, p.document_id) for p in rows]

    def doc_snapshot(rows):
        return [(d.id, d.doc_type, d.page_start, d.page_end) for d in rows]

    assert page_snapshot(first_pages) == page_snapshot(second_pages)
    assert doc_snapshot(first_docs) == doc_snapshot(second_docs)
    assert stale_id not in {d.id for d in second_docs}


@pytest.mark.asyncio
async def test_submission_without_readable_text_fails_and_writes_nothing(
    session_factory, s3, enqueued, tmp_path
):
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    await _add_file(session_factory, s3, app_id, sub.id, rev, _blank_pdf(2), "BANK_STATEMENT")
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path) == "failed:ERR_NO_READABLE_TEXT"

    app_row, sub_row, files = await _state(session_factory, app_id, sub.id)
    assert app_row.status == ApplicationStatus.FAILED
    assert sub_row.failure_code == "ERR_NO_READABLE_TEXT"
    assert files[0].status == "VALID"  # the file itself is fine; it just has no text
    pages, docs = await _split_rows(session_factory, sub.id)
    assert pages == [] and docs == []  # rolled back with the failure
    assert (await _events(session_factory, app_id))[-1].event_type == "SUBMISSION_FAILED"
