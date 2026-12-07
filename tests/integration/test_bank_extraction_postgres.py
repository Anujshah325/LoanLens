"""
Real PostgreSQL tests for M06 bank statement extraction through ingestion (P1-07): rows land in
`bank_transactions` with submission-wide page numbers, match the synthetic ground truth, re-runs
converge, and one crashing extractor does not fail the submission.
Skipped unless TEST_DATABASE_URL is set.
"""

# Fixtures are imported from test_submissions_postgres; ruff reports their use as redefinition.
# ruff: noqa: F811

import json
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.extractors import EXTRACTORS
from app.repositories.documents_repo import Document
from app.repositories.transactions_repo import BankTransaction
from app.services import ingestion_service
from app.services.document_pipeline import SplitterPipeline
from synth.generate import generate_dataset
from tests.integration.test_submissions_postgres import (  # noqa: F401  (fixtures)
    TEST_DB_URL,
    _add_file,
    _application,
    _complete,
    _events,
    _open,
    _pages,
    _reviewer,
    enqueued,
    s3,
    session_factory,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]


@pytest_asyncio.fixture(scope="module")
async def case(tmp_path_factory) -> dict:
    out = tmp_path_factory.mktemp("bank")
    dataset = generate_dataset(seed=13, count=1, name="bank", layouts_arg="L2", out_dir=out)
    files = dataset / "case_0001_files"
    truth = json.loads((dataset / "case_0001.ground_truth.json").read_text())
    return {
        "bank": (files / "bank_statement.pdf").read_bytes(),
        "form": (files / "application_form.pdf").read_bytes(),
        "combined": (dataset / "case_0001.pdf").read_bytes(),
        "truth": truth,
    }


async def _ingest(factory, sub_id, tmp_path):
    return await ingestion_service.ingest_submission(
        sub_id,
        session_factory=factory,
        temp_root=Path(tmp_path),
        pipeline=SplitterPipeline(llm_factory=lambda: None),
        on_processed=lambda _id: None,
    )


async def _rows(factory, sub_id):
    async with factory() as db:
        docs = (
            await db.execute(select(Document).where(Document.submission_id == sub_id))
        ).scalars().all()
        txns = (
            await db.execute(
                select(BankTransaction)
                .where(BankTransaction.submission_id == sub_id)
                .order_by(BankTransaction.row_index)
            )
        ).scalars().all()
        return list(docs), list(txns)


async def _labelled_submission(factory, s3, case):
    rev = await _reviewer(factory)
    app_id = await _application(factory, rev)
    sub = await _open(factory, app_id, rev)
    await _add_file(factory, s3, app_id, sub.id, rev, case["form"], "APPLICATION_FORM")
    await _add_file(factory, s3, app_id, sub.id, rev, case["bank"], "BANK_STATEMENT")
    await _complete(factory, app_id, sub.id, rev)
    return app_id, sub


@pytest.mark.asyncio
async def test_bank_rows_persisted_and_match_ground_truth(
    session_factory, s3, enqueued, case, tmp_path
):
    app_id, sub = await _labelled_submission(session_factory, s3, case)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"

    docs, txns = await _rows(session_factory, sub.id)
    bank = next(d for d in docs if d.doc_type == "BANK_STATEMENT")
    summary = bank.extraction_summary
    truth = case["truth"]["transactions"]
    assert bank.extraction_status == "EXTRACTED" and bank.extractor_version == "bank-1.0.0"
    assert summary["rows_total"] == len(truth) == len(txns)
    assert summary["balance_ok_ratio"] == "1.000000" and summary["issues"] == []
    assert summary["account_number_masked"].startswith("XXXX")
    assert summary["mapping_method"] == "RULE" and summary["newest_first"] is False

    form_pages = _pages(case["form"])
    for row, want in zip(txns, truth, strict=True):
        assert row.document_id == bank.id
        assert row.txn_date.isoformat() == want["txn_date"]
        assert (row.direction, f"{row.amount:.2f}") == (want["direction"], want["amount"])
        assert f"{row.balance:.2f}" == want["balance"]
        assert row.narration == want["narration"]
        assert row.balance_check_ok is True
        # Page numbers are submission-wide: the bank file comes after the application form.
        assert bank.page_start <= row.page_number <= bank.page_end
        assert row.page_number > form_pages
    assert txns[0].counterparty_key and isinstance(txns[0].rule_tags, list)

    processed = (await _events(session_factory, app_id))[-1]
    assert processed.payload["extraction_status_by_document"][str(bank.id)] == "EXTRACTED"


@pytest.mark.asyncio
async def test_rerun_rewrites_identical_transactions(
    session_factory, s3, enqueued, case, tmp_path
):
    from app.repositories.submissions_repo import Submission

    _, sub = await _labelled_submission(session_factory, s3, case)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"
    _, first = await _rows(session_factory, sub.id)
    async with session_factory() as db:
        (await db.get(Submission, sub.id)).status = "PROCESSING"
        await db.commit()
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"
    _, second = await _rows(session_factory, sub.id)

    def snap(rows):
        return [(r.id, r.row_index, r.txn_date, r.amount, r.balance, r.page_number) for r in rows]

    assert snap(first) == snap(second)


@pytest.mark.asyncio
async def test_crashing_extractor_fails_only_that_document(
    session_factory, s3, enqueued, case, tmp_path, monkeypatch
):
    class Boom:
        doc_type = EXTRACTORS[next(iter(EXTRACTORS))].doc_type
        version = "bank-test"

        def extract(self, data, *, llm):
            raise RuntimeError("parser exploded")

    monkeypatch.setitem(EXTRACTORS, Boom.doc_type, Boom())
    _, sub = await _labelled_submission(session_factory, s3, case)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"
    docs, txns = await _rows(session_factory, sub.id)
    bank = next(d for d in docs if d.doc_type == "BANK_STATEMENT")
    assert bank.extraction_status == "FAILED" and txns == []
    assert bank.extraction_summary["issues"][0]["code"] == "EXTRACTION_ERROR"


@pytest.mark.asyncio
async def test_same_statement_in_two_files_is_stored_once(
    session_factory, s3, enqueued, case, tmp_path
):
    """The labelled bank file and the combined PDF contain the same statement (different files,
    so not a duplicate *file*). Its rows must be stored once; the second copy is SKIPPED."""
    rev = await _reviewer(session_factory)
    app_id = await _application(session_factory, rev)
    sub = await _open(session_factory, app_id, rev)
    await _add_file(session_factory, s3, app_id, sub.id, rev, case["bank"], "BANK_STATEMENT")
    await _add_file(session_factory, s3, app_id, sub.id, rev, case["combined"])
    await _complete(session_factory, app_id, sub.id, rev)
    assert await _ingest(session_factory, sub.id, tmp_path) == "processed"

    docs, txns = await _rows(session_factory, sub.id)
    banks = sorted((d for d in docs if d.doc_type == "BANK_STATEMENT"), key=lambda d: d.page_start)
    assert [d.extraction_status for d in banks] == ["EXTRACTED", "SKIPPED"]
    assert banks[1].extraction_summary["reason"] == "duplicate_statement"
    assert len(txns) == len(case["truth"]["transactions"])
    assert {t.document_id for t in txns} == {banks[0].id}
