"""
Real PostgreSQL test for the M08 metrics service (P1-09): engine input is built from extracted
transactions + this run's classifications, metrics are stored with persistence rounding, a
recomputation replaces them, and FAILED statements are left out.
Skipped unless TEST_DATABASE_URL is set.
"""

# Fixtures are imported from other integration modules; ruff reports their use as redefinition.
# ruff: noqa: F811

from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.repositories.analysis_repo import AnalysisMetric
from app.repositories.documents_repo import Document
from app.repositories.transactions_repo import BankTransaction, TransactionClassification
from app.services.metrics_service import compute_and_store_metrics
from app.services.policy_service import get_active_profile
from tests.integration.test_bank_extraction_postgres import case  # noqa: F401  (fixture)
from tests.integration.test_classifier_postgres import _processed_submission
from tests.integration.test_submissions_postgres import (  # noqa: F401  (fixtures)
    TEST_DB_URL,
    enqueued,
    s3,
    session_factory,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]


async def _label_with_ground_truth(factory, run_id, sub_id, truth):
    """Stand in for a perfect classifier: store the synthetic ground-truth categories."""
    import uuid

    async with factory() as db:
        txns = (
            (
                await db.execute(
                    select(BankTransaction)
                    .where(BankTransaction.submission_id == sub_id)
                    .order_by(BankTransaction.row_index)
                )
            )
            .scalars()
            .all()
        )
        for t, g in zip(txns, truth, strict=True):
            db.add(
                TransactionClassification(
                    id=uuid.uuid4(),
                    analysis_run_id=run_id,
                    transaction_id=t.id,
                    category=g["category"],
                    confidence=Decimal("0.990"),
                    method="RULE",
                )
            )
        await db.commit()


async def _stored(factory, run_id):
    async with factory() as db:
        rows = (
            (
                await db.execute(
                    select(AnalysisMetric).where(AnalysisMetric.analysis_run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        return {(m.metric_key, m.period): m for m in rows}


@pytest.mark.asyncio
async def test_metrics_are_computed_from_db_and_match_ground_truth(
    session_factory, s3, enqueued, case, tmp_path
):
    app_id, sub_id, run_id = await _processed_submission(session_factory, s3, case, tmp_path)
    await _label_with_ground_truth(session_factory, run_id, sub_id, case["truth"]["transactions"])
    async with session_factory() as db:
        _, spec = await get_active_profile(db, "working_capital_small")
        await compute_and_store_metrics(
            db, analysis_run_id=run_id, application_id=app_id, submission_id=sub_id, spec=spec
        )
        await db.commit()
    stored = await _stored(session_factory, run_id)
    expected = case["truth"]["expected_metrics"]
    # The application in these tests is not the synthetic one, so compare only metrics that
    # depend on the bank statement alone.
    for key in (
        "verified_monthly_revenue",
        "non_operating_credit_ratio",
        "cash_deposit_ratio",
        "average_daily_balance",
        "bounce_count",
        "detected_emi_total",
        "top_customer_concentration_ratio",
        "window_months",
    ):
        assert stored[(key, None)].value == Decimal(str(expected[key])), key
    assert stored[("verified_monthly_revenue", None)].value.as_tuple().exponent == -6  # NUMERIC
    monthly = [m for (k, p), m in stored.items() if k == "monthly_operating_credits"]
    assert len(monthly) == expected["window_months"]
    assert stored[("balance_check_ok_ratio", None)].value == Decimal("1")

    # Recompute after the only statement is marked FAILED: rows are replaced, not duplicated,
    # and the failed statement no longer feeds the metrics.
    async with session_factory() as db:
        await db.execute(
            update(Document)
            .where(Document.submission_id == sub_id, Document.doc_type == "BANK_STATEMENT")
            .values(extraction_status="FAILED")
        )
        _, spec = await get_active_profile(db, "working_capital_small")
        await compute_and_store_metrics(
            db, analysis_run_id=run_id, application_id=app_id, submission_id=sub_id, spec=spec
        )
        await db.commit()
    again = await _stored(session_factory, run_id)
    assert again[("verified_monthly_revenue", None)].value is None
    assert again[("window_months", None)].details["reason"] == "no_bank_statements"
    assert again[("window_months", None)].details["excluded_statements"]
    assert not any(k == "monthly_operating_credits" for k, _ in again)
