"""
Real PostgreSQL tests for the M07 classifier (P1-08): classifications are stored per analysis
run, re-runs upsert in place, and inputs come from lender-side data.
Skipped unless TEST_DATABASE_URL is set.
"""

# Fixtures are imported from other integration modules; ruff reports their use as redefinition.
# ruff: noqa: F811

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.domain.enums import AnalysisRunStatus
from app.repositories.analysis_repo import AnalysisRun
from app.repositories.transactions_repo import BankTransaction, TransactionClassification
from app.services import ingestion_service
from app.services.classifier import (
    PROMPT_VERSION,
    build_classifier_inputs,
    classify_transactions,
)
from app.services.document_pipeline import SplitterPipeline
from app.services.policy_service import get_active_profile
from tests.integration.test_bank_extraction_postgres import case  # noqa: F401  (fixture)
from tests.integration.test_submissions_postgres import (  # noqa: F401  (fixtures)
    TEST_DB_URL,
    _add_file,
    _application,
    _complete,
    _open,
    _reviewer,
    enqueued,
    s3,
    session_factory,
)
from tests.unit.test_classifier import StubLLM

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]


async def _processed_submission(factory, s3, case, tmp_path):
    rev = await _reviewer(factory)
    app_id = await _application(factory, rev)
    sub = await _open(factory, app_id, rev)
    await _add_file(factory, s3, app_id, sub.id, rev, case["bank"], "BANK_STATEMENT")
    await _complete(factory, app_id, sub.id, rev)
    outcome = await ingestion_service.ingest_submission(
        sub.id,
        session_factory=factory,
        temp_root=Path(tmp_path),
        pipeline=SplitterPipeline(llm_factory=lambda: None),
        on_processed=lambda _id: None,
    )
    assert outcome == "processed"
    run_id = uuid.uuid4()
    async with factory() as db:
        profile_row, _ = await get_active_profile(db, "working_capital_small")
        db.add(
            AnalysisRun(
                id=run_id,
                application_id=app_id,
                submission_id=sub.id,
                thread_id=str(run_id),
                status=str(AnalysisRunStatus.RUNNING),
                policy_profile_id=profile_row.id,
                prompt_versions={},
                started_at=datetime.now(UTC),
            )
        )
        await db.commit()
    return app_id, sub.id, run_id


async def _stored(factory, run_id):
    async with factory() as db:
        rows = await db.execute(
            select(TransactionClassification, BankTransaction)
            .join(BankTransaction, BankTransaction.id == TransactionClassification.transaction_id)
            .where(TransactionClassification.analysis_run_id == run_id)
            .order_by(BankTransaction.row_index)
        )
        return list(rows.all())


@pytest.mark.asyncio
async def test_classifications_are_stored_per_run_and_upserted(
    session_factory, s3, enqueued, case, tmp_path
):
    app_id, sub_id, run_id = await _processed_submission(session_factory, s3, case, tmp_path)
    async with session_factory() as db:
        context, own_names = await build_classifier_inputs(db, app_id, sub_id)
    assert context["business_name"] == "Sample Traders"
    assert context["account_holders"] and own_names[0] == "Sample Traders"

    def credit_revenue_debit_supplier(item):
        return ("OPERATING_REVENUE" if item["direction"] == "CREDIT" else "SUPPLIER_PAYMENT"), "0.9"

    async with session_factory() as db:
        stats = await classify_transactions(
            db,
            run_id,
            sub_id,
            llm=StubLLM(credit_revenue_debit_supplier),
            context=context,
            own_names=own_names,
        )
        await db.commit()
    stored = await _stored(session_factory, run_id)
    truth = case["truth"]["transactions"]
    assert stats.total == len(stored) == len(truth)
    for cls, _txn in stored:
        if cls.method == "RULE":
            assert cls.prompt_version is None and cls.confidence == Decimal("0.990")
        else:
            assert cls.method == "LLM" and cls.prompt_version == PROMPT_VERSION
            assert cls.confidence == Decimal("0.900")
    rule_rows = [(c, t) for c, t in stored if c.method == "RULE"]
    for cls, txn in rule_rows:  # rules must agree with the ground truth
        assert cls.category == truth[txn.row_index - 1]["category"]
    first_ids = {c.id for c, _ in stored}

    # Same run classified again (e.g. a retried workflow node) with an unavailable LLM:
    # rows are updated in place, never duplicated.
    async with session_factory() as db:
        again = await classify_transactions(
            db, run_id, sub_id, llm=None, context=context, own_names=own_names
        )
        await db.commit()
    stored_again = await _stored(session_factory, run_id)
    assert {c.id for c, _ in stored_again} == first_ids
    assert again.batches_failed >= 1
    assert {c.method for c, _ in stored_again} <= {"RULE", "NONE"}
    assert all(c.category == "UNCLASSIFIED" for c, _ in stored_again if c.method == "NONE")
