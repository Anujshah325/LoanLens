"""
Real PostgreSQL test for the M09 reconciliation service (P1-10): input built from the DB,
findings stored with resolvable citations, re-runs replace RULE findings only, identity values
harvested only from identity documents. Skipped unless TEST_DATABASE_URL is set.
"""

# Fixtures are imported from other integration modules; ruff reports their use as redefinition.
# ruff: noqa: F811

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from app.repositories.analysis_repo import Finding
from app.repositories.applications_repo import LoanApplication
from app.repositories.documents_repo import Document, SubmissionPage
from app.repositories.transactions_repo import BankTransaction
from app.services.metrics_service import compute_and_store_metrics
from app.services.policy_service import get_active_profile
from app.services.reconciliation_service import list_findings, reconcile_and_store
from tests.integration.test_bank_extraction_postgres import case  # noqa: F401  (fixture)
from tests.integration.test_classifier_postgres import _processed_submission
from tests.integration.test_metrics_postgres import _label_with_ground_truth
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


async def _run(factory, run_id, app_id, sub_id):
    async with factory() as db:
        _, spec = await get_active_profile(db, "working_capital_small")
        metrics = await compute_and_store_metrics(
            db, analysis_run_id=run_id, application_id=app_id, submission_id=sub_id, spec=spec
        )
        findings = await reconcile_and_store(
            db,
            analysis_run_id=run_id,
            application_id=app_id,
            submission_id=sub_id,
            spec=spec,
            metrics=metrics,
        )
        await db.commit()
    return findings


@pytest.mark.asyncio
async def test_findings_are_stored_with_resolvable_citations(
    session_factory, s3, enqueued, case, tmp_path
):
    app_id, sub_id, run_id = await _processed_submission(session_factory, s3, case, tmp_path)
    await _label_with_ground_truth(session_factory, run_id, sub_id, case["truth"]["transactions"])
    findings = await _run(session_factory, run_id, app_id, sub_id)
    found = {f.code for f in findings}
    # Profile requires GST and ITR; the synthetic account holder is not "Sample Traders".
    assert {"FND_DOC_MISSING_REQUIRED", "FND_ID_NAME_MISMATCH"} <= found
    missing = sorted(f.values["doc_type"] for f in findings if f.code == "FND_DOC_MISSING_REQUIRED")
    assert missing == ["GST_RETURN", "ITR"]
    planted = {a["expected_finding"] for a in case["truth"]["planted_anomalies"]}
    bank_only = {c for c in planted if c.startswith(("FND_BANK_", "FND_POL_"))}
    assert bank_only <= found  # bank-driven planted findings are raised from DB data too

    async with session_factory() as db:
        stored = await list_findings(db, run_id)
        docs = {
            d.id: d
            for d in (
                await db.execute(select(Document).where(Document.submission_id == sub_id))
            ).scalars()
        }
        txns = {
            t.id: t
            for t in (
                await db.execute(
                    select(BankTransaction).where(BankTransaction.submission_id == sub_id)
                )
            ).scalars()
        }
    assert len(stored) == len(findings)
    for f in stored:
        assert f.citations, f.code
        for c in f.citations:
            if "document_id" in c:  # every page citation resolves to a real document page
                doc = docs[uuid.UUID(c["document_id"])]
                assert doc.page_start <= c["page_number"] <= doc.page_end
            else:
                assert c["field"]
            if "transaction_id" in c:
                assert txns[uuid.UUID(c["transaction_id"])].page_number == c["page_number"]

    # A SYSTEM finding from another node survives a re-run; RULE findings are replaced.
    async with session_factory() as db:
        db.add(
            Finding(
                id=uuid.uuid4(),
                analysis_run_id=run_id,
                code="FND_SYS_AI_REVIEW_FAILED",
                category="SYSTEM",
                severity="HIGH",
                source="SYSTEM",
                title="t",
                description="d",
                citations=[{"field": "workflow"}],
                values={},
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()
    again = await _run(session_factory, run_id, app_id, sub_id)
    async with session_factory() as db:
        stored = await list_findings(db, run_id)
    assert len(stored) == len(again) + 1
    assert sum(f.source == "SYSTEM" for f in stored) == 1


@pytest.mark.asyncio
async def test_identity_values_come_only_from_identity_documents(
    session_factory, s3, enqueued, case, tmp_path
):
    app_id, sub_id, run_id = await _processed_submission(session_factory, s3, case, tmp_path)
    await _label_with_ground_truth(session_factory, run_id, sub_id, case["truth"]["transactions"])
    async with session_factory() as db:
        page = (
            (
                await db.execute(
                    select(SubmissionPage)
                    .where(SubmissionPage.submission_id == sub_id)
                    .order_by(SubmissionPage.page_number)
                )
            )
            .scalars()
            .first()
        )
        page.page_text += "\nPAN: ZZQQQ9999Q"  # a PAN printed on a bank statement page
        await db.commit()
    assert "FND_ID_PAN_MISMATCH" not in {
        f.code for f in await _run(session_factory, run_id, app_id, sub_id)
    }

    async with session_factory() as db:  # the same page as a KYC document → checked
        await db.execute(
            update(Document).where(Document.id == page.document_id).values(doc_type="KYC")
        )
        await db.execute(
            update(LoanApplication)
            .where(LoanApplication.id == app_id)
            .values(declared_pan="ZZAAA1111A")
        )
        await db.commit()
    findings = await _run(session_factory, run_id, app_id, sub_id)
    (pan,) = [f for f in findings if f.code == "FND_ID_PAN_MISMATCH"]
    assert (pan.values["declared"], pan.values["observed"]) == ("ZZAAA1111A", "ZZQQQ9999Q")
    assert pan.severity == "CRITICAL" and pan.citations[0].page_number == page.page_number
