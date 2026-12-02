"""Unit tests for Phase-1 SQLAlchemy repositories with mocked AsyncSessions (P1-01)."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.repositories.analysis_repo import (
    AnalysisMetric,
    AnalysisRun,
    Finding,
    get_analysis_run_by_id,
    get_latest_run_for_application,
    insert_analysis_metrics,
    insert_analysis_run,
    insert_findings,
    list_findings_for_run,
    list_metrics_for_run,
)
from app.repositories.applications_repo import (
    LoanApplication,
    get_application_by_external_ref,
    get_application_by_id,
    insert_application,
    list_applications,
)
from app.repositories.decisions_repo import (
    CreditMemo,
    Decision,
    get_decision_for_application,
    get_latest_memo_for_run,
    insert_credit_memo,
    insert_decision,
)
from app.repositories.documents_repo import (
    Document,
    SubmissionPage,
    get_submission_page,
    insert_documents,
    insert_submission_pages,
    list_documents_for_submission,
    list_pages_for_submission,
)
from app.repositories.policies_repo import (
    PolicyProfile,
    deactivate_policy_profiles,
    get_active_policy_profile,
    get_policy_profile_by_id,
    get_policy_profile_by_version,
    insert_policy_profile,
    list_active_policy_profiles,
)
from app.repositories.submissions_repo import (
    Submission,
    SubmissionFile,
    get_max_submission_version,
    get_submission_by_id,
    insert_submission,
    insert_submission_file,
    list_files_for_submission,
    list_submissions_for_application,
)
from app.repositories.transactions_repo import (
    BankTransaction,
    TransactionClassification,
    insert_bank_transactions,
    insert_transaction_classifications,
    list_classifications_for_run,
    list_transactions_for_submission,
)


def _mock_db(scalar=None, scalars_list=None) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.add_all = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalar_one.return_value = scalar
    scalars_mock = MagicMock()
    scalars_mock.all.return_value = scalars_list if scalars_list is not None else []
    result.scalars.return_value = scalars_mock
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_policies_repo_crud():
    now = datetime.now(UTC)
    row = PolicyProfile(
        id=uuid.uuid4(),
        profile_key="working_capital_small",
        version="1.0.0",
        name="Working Capital Small",
        content={"rules": []},
        content_hash="a" * 64,
        is_active=True,
        loaded_at=now,
    )
    db = _mock_db(scalar=row, scalars_list=[row])
    assert await insert_policy_profile(db, row) is row
    db.add.assert_called_once_with(row)
    db.flush.assert_awaited_once()
    assert await get_active_policy_profile(db, "working_capital_small") is row
    assert await get_policy_profile_by_version(db, "working_capital_small", "1.0.0") is row
    assert await get_policy_profile_by_id(db, row.id) is row
    assert await list_active_policy_profiles(db) == [row]
    await deactivate_policy_profiles(db, "working_capital_small")
    assert db.execute.await_count == 5


@pytest.mark.asyncio
async def test_applications_repo_crud():
    now = datetime.now(UTC)
    app_row = LoanApplication(
        id=uuid.uuid4(),
        external_ref="LOS-1",
        policy_profile_key="working_capital_small",
        status="DRAFT",
        business_name="Synthetic Co",
        applicant_name="Synthetic User",
        requested_amount=Decimal("500000.00"),
        requested_tenure_months=12,
        declared_monthly_revenue=Decimal("100000.00"),
        declared_existing_emi_total=Decimal("0.00"),
        created_by=uuid.uuid4(),
        created_at=now,
        updated_at=now,
    )
    db = _mock_db(scalar=app_row, scalars_list=[app_row])
    db.execute.return_value.all.return_value = [(app_row, None)]
    assert await insert_application(db, app_row) is app_row
    assert await get_application_by_id(db, app_row.id) is app_row
    assert await get_application_by_external_ref(db, "LOS-1") is app_row
    assert await list_applications(db, status="DRAFT", limit=10) == [(app_row, None)]


@pytest.mark.asyncio
async def test_submissions_and_files_repo():
    now = datetime.now(UTC)
    sub = Submission(
        id=uuid.uuid4(),
        application_id=uuid.uuid4(),
        version_no=1,
        status="PENDING_UPLOAD",
        file_count=1,
        uploaded_by=uuid.uuid4(),
        created_at=now,
    )
    sf = SubmissionFile(
        id=uuid.uuid4(),
        submission_id=sub.id,
        file_index=1,
        storage_key=f"submissions/{sub.application_id}/files/1.pdf",
        content_type="application/pdf",
        status="PENDING_UPLOAD",
        created_at=now,
    )
    db = _mock_db(scalar=sub, scalars_list=[sub])
    assert await insert_submission(db, sub) is sub
    assert await get_submission_by_id(db, sub.id) is sub
    assert await list_submissions_for_application(db, sub.application_id) == [sub]

    db_max = _mock_db(scalar=2)
    assert await get_max_submission_version(db_max, sub.application_id) == 2

    db_files = _mock_db(scalars_list=[sf])
    assert await insert_submission_file(db_files, sf) is sf
    assert await list_files_for_submission(db_files, sub.id) == [sf]


@pytest.mark.asyncio
async def test_documents_and_pages_repo():
    now = datetime.now(UTC)
    doc = Document(
        id=uuid.uuid4(),
        submission_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        doc_type="BANK_STATEMENT",
        page_start=1,
        page_end=4,
        text_method="PDF_TEXT",
        confidence=Decimal("0.980"),
        extraction_status="EXTRACTED",
        extraction_summary={},
        created_at=now,
    )
    page = SubmissionPage(
        id=uuid.uuid4(),
        submission_id=doc.submission_id,
        page_number=1,
        file_id=doc.file_id,
        page_in_file=1,
        page_text="Account Statement",
        char_count=17,
        has_text_layer=True,
        text_method="PDF_TEXT",
        detected_type="BANK_STATEMENT",
        confidence=Decimal("0.990"),
        method="RULE",
        signals={"hits": ["account statement"]},
        document_id=doc.id,
    )
    db_docs = _mock_db(scalars_list=[doc])
    assert await insert_documents(db_docs, [doc]) == [doc]
    assert await list_documents_for_submission(db_docs, doc.submission_id) == [doc]

    db_pages = _mock_db(scalar=page, scalars_list=[page])
    assert await insert_submission_pages(db_pages, [page]) == [page]
    assert await get_submission_page(db_pages, doc.submission_id, 1) is page
    assert await list_pages_for_submission(db_pages, doc.submission_id) == [page]


@pytest.mark.asyncio
async def test_transactions_analysis_and_decisions_repos():
    now = datetime.now(UTC)
    run_id = uuid.uuid4()
    sub_id = uuid.uuid4()
    app_id = uuid.uuid4()
    txn = BankTransaction(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        submission_id=sub_id,
        row_index=1,
        page_number=1,
        txn_date=date(2026, 4, 1),
        narration="UPI/CREDIT",
        direction="CREDIT",
        amount=Decimal("1000.00"),
        rule_tags=[],
    )
    cls_row = TransactionClassification(
        id=uuid.uuid4(),
        analysis_run_id=run_id,
        transaction_id=txn.id,
        category="OPERATING_REVENUE",
        confidence=Decimal("0.950"),
        method="LLM",
    )
    db_txns = _mock_db(scalars_list=[txn])
    assert await insert_bank_transactions(db_txns, [txn]) == [txn]
    assert await list_transactions_for_submission(db_txns, sub_id, direction="CREDIT") == [txn]

    db_cls = _mock_db(scalars_list=[cls_row])
    assert await insert_transaction_classifications(db_cls, [cls_row]) == [cls_row]
    assert await list_classifications_for_run(db_cls, run_id) == [cls_row]

    run = AnalysisRun(
        id=run_id,
        application_id=app_id,
        submission_id=sub_id,
        thread_id=str(run_id),
        status="RUNNING",
        policy_profile_id=uuid.uuid4(),
        prompt_versions={"classifier": "v1.0.0"},
        started_at=now,
    )
    metric = AnalysisMetric(
        id=uuid.uuid4(),
        analysis_run_id=run_id,
        metric_key="verified_monthly_revenue",
        period=None,
        value=Decimal("312450.750000"),
        unit="INR",
        details={},
    )
    finding = Finding(
        id=uuid.uuid4(),
        analysis_run_id=run_id,
        code="FND_REC_DECLARED_REVENUE_MISMATCH",
        category="DECLARED_VS_PROVEN",
        severity="HIGH",
        source="RULE",
        title="Declared revenue differs from bank credits",
        description="Observed monthly revenue is lower than declared.",
        citations=[{"document_id": str(txn.document_id), "page_number": 1}],
        values={"declared": "500000.00", "observed": "312450.75"},
        created_at=now,
    )
    db_run = _mock_db(scalar=run, scalars_list=[metric])
    assert await insert_analysis_run(db_run, run) is run
    assert await get_analysis_run_by_id(db_run, run_id) is run
    assert await get_latest_run_for_application(db_run, app_id) is run
    assert await insert_analysis_metrics(db_run, [metric]) == [metric]
    assert await list_metrics_for_run(db_run, run_id) == [metric]

    db_find = _mock_db(scalars_list=[finding])
    assert await insert_findings(db_find, [finding]) == [finding]
    assert await list_findings_for_run(db_find, run_id, severity="HIGH") == [finding]

    decision = Decision(
        id=uuid.uuid4(),
        application_id=app_id,
        analysis_run_id=run_id,
        decision="APPROVED",
        comments="Verified",
        reviewer_id=uuid.uuid4(),
        decided_at=now,
        resulting_status="REFERRED_FOR_SANCTION",
    )
    memo = CreditMemo(
        id=uuid.uuid4(),
        application_id=app_id,
        analysis_run_id=run_id,
        decision_id=decision.id,
        version=1,
        content_markdown="# Credit Memo",
        content_hash="b" * 64,
        generated_at=now,
    )
    db_dec = _mock_db(scalar=decision)
    assert await insert_decision(db_dec, decision) is decision
    assert await get_decision_for_application(db_dec, app_id) is decision

    db_memo = _mock_db(scalar=memo)
    assert await insert_credit_memo(db_memo, memo) is memo
    assert await get_latest_memo_for_run(db_memo, run_id) is memo
