"""Unit tests for review package builder & decision submission/recording (M13, P1-12)."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.errors import (
    CommentsRequiredError,
    ForbiddenError,
    InvalidStateError,
    NotFoundError,
    StaleAnalysisError,
    ValidationFailedError,
)
from app.domain.enums import (
    AnalysisRunStatus,
    ApplicationStatus,
    AuditEventType,
    DecisionType,
    ReviewerRole,
)
from app.repositories.analysis_repo import AnalysisMetric, AnalysisRun, Finding
from app.repositories.applications_repo import LoanApplication
from app.repositories.decisions_repo import CreditMemo
from app.repositories.documents_repo import Document, SubmissionPage
from app.repositories.policies_repo import PolicyProfile
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import Submission, SubmissionFile
from app.repositories.transactions_repo import BankTransaction, TransactionClassification
from app.services.decision_service import DecisionPayload, record_decision, submit_decision
from app.services.policy_service import load_profile_file
from app.services.review_package import (
    build_manifest_view,
    get_page_evidence_payload,
    get_review_package_payload,
    get_transactions_payload,
)

PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"
WC_SPEC = load_profile_file(PROFILES_DIR / "working_capital_small.yaml").spec


def _reviewer(
    role: ReviewerRole = ReviewerRole.UNDERWRITER, rev_id: uuid.UUID | None = None
) -> Reviewer:
    return Reviewer(
        id=rev_id or uuid.uuid4(),
        display_name=f"rev-{role.lower()}",
        email=f"{role.lower()}@example.com",
        role=str(role),
        api_key_prefix="ll_test_pref",
        api_key_hash="0" * 64,
        is_active=True,
        created_at=datetime.now(UTC),
    )


def _application(
    *, created_by: uuid.UUID, status: ApplicationStatus = ApplicationStatus.IN_REVIEW
) -> LoanApplication:
    now = datetime.now(UTC)
    return LoanApplication(
        id=uuid.uuid4(),
        external_ref="APP-REV-1",
        policy_profile_key="working_capital_small",
        status=str(status),
        business_name="Apex Logistics Pvt Ltd",
        applicant_name="Neha Gupta",
        declared_pan="ABCDE1234F",
        declared_gstin="27ABCDE1234F1Z5",
        requested_amount=Decimal("1000000.00"),
        requested_tenure_months=12,
        requested_interest_rate_annual=Decimal("0.180000"),
        declared_monthly_revenue=Decimal("500000.00"),
        declared_annual_turnover=Decimal("6000000.00"),
        declared_existing_emi_total=Decimal("10000.00"),
        loan_purpose="Working capital",
        created_by=created_by,
        created_at=now,
        updated_at=now,
        submitted_at=now,
        decided_at=None,
    )


def _profile_row() -> PolicyProfile:
    return PolicyProfile(
        id=uuid.uuid4(),
        profile_key="working_capital_small",
        version="1.0.0",
        name="Working capital small",
        content={},
        content_hash="e" * 64,
        is_active=True,
        loaded_at=datetime.now(UTC),
    )


def _run(
    *,
    app_id: uuid.UUID,
    sub_id: uuid.UUID,
    prof_id: uuid.UUID,
    status: AnalysisRunStatus = AnalysisRunStatus.AWAITING_DECISION,
    risk_tier: int = 2,
    started_at: datetime | None = None,
) -> AnalysisRun:
    run_id = uuid.uuid4()
    ts = started_at or datetime.now(UTC)
    return AnalysisRun(
        id=run_id,
        application_id=app_id,
        submission_id=sub_id,
        thread_id=f"run:{run_id}",
        status=str(status),
        policy_profile_id=prof_id,
        prompt_versions={"splitter": "v1"},
        llm_provider="mock",
        llm_model="mock",
        risk_tier=risk_tier,
        tier_reasons=[{"source": "FINDING", "ref": "TEST", "tier": risk_tier}],
        started_at=ts,
        awaiting_decision_at=ts,
        completed_at=None,
    )


@pytest.mark.asyncio
async def test_build_manifest_view_detects_mismatches_missing_and_duplicates():
    now = datetime.now(UTC)
    sub_id = uuid.uuid4()
    f1_id, f2_id, f3_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    files = [
        SubmissionFile(
            id=f1_id,
            submission_id=sub_id,
            file_index=0,
            original_filename="declared_bank.pdf",
            content_type="application/pdf",
            file_size_bytes=1024,
            storage_key="k1",
            file_checksum="a" * 64,
            status="VALID",
            declared_doc_type="BANK_STATEMENT",
            page_count=2,
            first_page_number=1,
            created_at=now,
        ),
        SubmissionFile(
            id=f2_id,
            submission_id=sub_id,
            file_index=1,
            original_filename="bundle.pdf",
            content_type="application/pdf",
            file_size_bytes=2048,
            storage_key="k2",
            file_checksum="b" * 64,
            status="VALID",
            declared_doc_type="GST_RETURN",
            page_count=2,
            first_page_number=3,
            created_at=now,
        ),
        SubmissionFile(
            id=f3_id,
            submission_id=sub_id,
            file_index=2,
            original_filename="dup_bank.pdf",
            content_type="application/pdf",
            file_size_bytes=1024,
            storage_key="k3",
            file_checksum="a" * 64,
            status="VALID",
            declared_doc_type=None,
            page_count=1,
            first_page_number=5,
            created_at=now,
        ),
    ]
    d_whole = Document(
        id=uuid.uuid4(),
        submission_id=sub_id,
        file_id=f1_id,
        doc_type="GST_RETURN",
        declared_doc_type="BANK_STATEMENT",
        type_verified=False,
        page_start=1,
        page_end=2,
        text_method="PDF_TEXT",
        confidence=Decimal("0.920"),
        extraction_status="SKIPPED",
        extraction_summary={},
        created_at=now,
    )
    d_ok = Document(
        id=uuid.uuid4(),
        submission_id=sub_id,
        file_id=f2_id,
        doc_type="GST_RETURN",
        declared_doc_type="GST_RETURN",
        type_verified=True,
        page_start=3,
        page_end=3,
        text_method="PDF_TEXT",
        confidence=Decimal("0.950"),
        extraction_status="SKIPPED",
        extraction_summary={},
        created_at=now,
    )
    d_extra = Document(
        id=uuid.uuid4(),
        submission_id=sub_id,
        file_id=f2_id,
        doc_type="UNKNOWN",
        declared_doc_type="GST_RETURN",
        type_verified=False,
        page_start=4,
        page_end=4,
        text_method="NONE",
        confidence=Decimal("0.100"),
        extraction_status="SKIPPED",
        extraction_summary={},
        created_at=now,
    )
    pages = [
        SubmissionPage(
            id=uuid.uuid4(),
            submission_id=sub_id,
            page_number=4,
            file_id=f2_id,
            page_in_file=2,
            page_text="",
            char_count=0,
            has_text_layer=False,
            text_method="NONE",
            detected_type="UNKNOWN",
            confidence=Decimal("0.100"),
            method="NONE",
            signals={},
            document_id=d_extra.id,
        ),
        SubmissionPage(
            id=uuid.uuid4(),
            submission_id=sub_id,
            page_number=5,
            file_id=f3_id,
            page_in_file=1,
            page_text="",
            char_count=0,
            has_text_layer=False,
            text_method="NONE",
            detected_type="BANK_STATEMENT",
            confidence=Decimal("0.900"),
            method="RULE",
            signals={"reason": "duplicate_file"},
            document_id=None,
        ),
    ]

    with (
        patch(
            "app.services.review_package.list_documents_for_submission",
            AsyncMock(return_value=[d_whole, d_ok, d_extra]),
        ),
        patch(
            "app.services.review_package.list_pages_for_submission", AsyncMock(return_value=pages)
        ),
        patch(
            "app.services.review_package.list_files_for_submission", AsyncMock(return_value=files)
        ),
    ):
        manifest = await build_manifest_view(AsyncMock(), submission_id=sub_id, spec=WC_SPEC)

    assert manifest["entries"][0]["mismatch"] == "WHOLE_FILE"
    assert manifest["entries"][1]["mismatch"] is None
    assert manifest["entries"][2]["mismatch"] == "EXTRA_DOCUMENT"
    # BANK_STATEMENT & ITR are absent from present docs (GST_RETURN is present).
    assert manifest["missing_required_documents"] == ["BANK_STATEMENT", "ITR"]
    assert manifest["unknown_page_numbers"] == [4]
    # Page 5 is duplicate_file, so only page 4 is counted as image-only.
    assert manifest["image_only_page_numbers"] == [4]
    assert manifest["duplicate_files"] == [
        {"file_id": str(f3_id), "original_filename": "dup_bank.pdf"}
    ]


@pytest.mark.asyncio
async def test_review_package_orders_findings_switches_run_and_forbids_intake():
    creator_id = uuid.uuid4()
    app_row = _application(created_by=creator_id)
    prof = _profile_row()
    now = datetime.now(UTC)
    sub_old = Submission(
        id=uuid.uuid4(),
        application_id=app_row.id,
        version_no=1,
        status="PROCESSED",
        set_checksum="old" * 21 + "o",
        file_count=1,
        page_count=2,
        uploaded_by=creator_id,
        created_at=now,
    )
    sub_new = Submission(
        id=uuid.uuid4(),
        application_id=app_row.id,
        version_no=2,
        status="PROCESSED",
        set_checksum="new" * 21 + "n",
        file_count=1,
        page_count=2,
        uploaded_by=creator_id,
        created_at=now,
    )
    run_old = _run(app_id=app_row.id, sub_id=sub_old.id, prof_id=prof.id, risk_tier=1)
    run_new = _run(app_id=app_row.id, sub_id=sub_new.id, prof_id=prof.id, risk_tier=3)

    intake = _reviewer(ReviewerRole.INTAKE)
    with pytest.raises(ForbiddenError):
        await get_review_package_payload(AsyncMock(), application_id=app_row.id, reviewer=intake)

    underwriter = _reviewer(ReviewerRole.UNDERWRITER)
    fake_app_view = SimpleNamespace(
        model_dump=lambda mode="json": {"id": str(app_row.id), "status": app_row.status}
    )
    findings = [
        Finding(
            id=uuid.uuid4(),
            analysis_run_id=run_new.id,
            code="C_LOW",
            category="BANKING_BEHAVIOUR",
            severity="LOW",
            source="RULE",
            title="Low finding",
            description="desc",
            citations=[{"page_number": 1}],
            values={},
            created_at=now,
        ),
        Finding(
            id=uuid.uuid4(),
            analysis_run_id=run_new.id,
            code="C_CRIT",
            category="DECLARED_VS_PROVEN",
            severity="CRITICAL",
            source="RULE",
            title="Critical finding",
            description="desc",
            citations=[{"page_number": 2}],
            values={},
            created_at=now,
        ),
    ]
    metrics = [
        AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_new.id,
            metric_key="verified_monthly_revenue",
            period=None,
            value=Decimal("400000.00"),
            unit="INR",
            details={},
        ),
        AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_new.id,
            metric_key="window_months",
            period=None,
            value=Decimal("12"),
            unit="MONTHS",
            details={},
        ),
    ]

    with (
        patch("app.services.review_package.get_application_by_id", AsyncMock(return_value=app_row)),
        patch(
            "app.services.review_package.list_runs_for_application",
            AsyncMock(return_value=[run_new, run_old]),
        ),
        patch(
            "app.services.review_package.list_submissions_for_application",
            AsyncMock(return_value=[sub_new, sub_old]),
        ),
        patch(
            "app.services.review_package.get_submission_by_id",
            AsyncMock(side_effect=[sub_new, sub_old]),
        ),
        patch(
            "app.services.review_package.get_profile_by_id", AsyncMock(return_value=(prof, WC_SPEC))
        ),
        patch(
            "app.services.review_package.get_application_view",
            AsyncMock(return_value=fake_app_view),
        ),
        patch("app.services.review_package.list_metrics_for_run", AsyncMock(return_value=metrics)),
        patch(
            "app.services.review_package.list_findings_for_run", AsyncMock(return_value=findings)
        ),
        patch(
            "app.services.review_package.build_manifest_view",
            AsyncMock(
                return_value={
                    "entries": [],
                    "missing_required_documents": [],
                    "unknown_page_numbers": [],
                    "image_only_page_numbers": [],
                    "duplicate_files": [],
                }
            ),
        ),
        patch("app.services.review_package.get_latest_memo_for_run", AsyncMock(return_value=None)),
    ):
        pkg = await get_review_package_payload(
            AsyncMock(), application_id=app_row.id, reviewer=underwriter
        )
        pkg_old = await get_review_package_payload(
            AsyncMock(),
            application_id=app_row.id,
            reviewer=underwriter,
            analysis_run_id=run_old.id,
        )

    assert pkg["analysis_run"]["id"] == str(run_new.id)
    assert pkg["comments_required"] is True
    assert [f["severity"] for f in pkg["findings"]] == ["CRITICAL", "LOW"]
    assert pkg["key_metrics"]["window_months"] == 12
    assert pkg["key_metrics"]["verified_monthly_revenue"] == "400000.00"
    assert "# Credit Review Memo — Apex Logistics Pvt Ltd" in pkg["memo_draft_markdown"]
    assert len(pkg["available_runs"]) == 2
    assert pkg_old["analysis_run"]["id"] == str(run_old.id)
    assert pkg_old["comments_required"] is False


@pytest.mark.asyncio
async def test_transactions_cursor_pagination_and_page_evidence_validation():
    creator = uuid.uuid4()
    app_row = _application(created_by=creator)
    prof = _profile_row()
    sub = Submission(
        id=uuid.uuid4(),
        application_id=app_row.id,
        version_no=1,
        status="PROCESSED",
        set_checksum="c" * 64,
        file_count=1,
        page_count=1,
        uploaded_by=creator,
        created_at=datetime.now(UTC),
    )
    run = _run(app_id=app_row.id, sub_id=sub.id, prof_id=prof.id)
    underwriter = _reviewer(ReviewerRole.UNDERWRITER)

    tx1 = BankTransaction(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        submission_id=sub.id,
        row_index=1,
        page_number=1,
        txn_date=date(2026, 6, 1),
        value_date=None,
        narration="NEFT CUSTOMER PAYMENT",
        reference="R1",
        direction="CREDIT",
        amount=Decimal("50000.00"),
        balance=Decimal("150000.00"),
        balance_check_ok=True,
        counterparty_key="customer_a",
        rule_tags=[],
    )
    tx2 = BankTransaction(
        id=uuid.uuid4(),
        document_id=tx1.document_id,
        submission_id=sub.id,
        row_index=2,
        page_number=1,
        txn_date=date(2026, 6, 2),
        value_date=None,
        narration="HDFC EMI AUTODEBIT",
        reference=None,
        direction="DEBIT",
        amount=Decimal("12000.00"),
        balance=Decimal("138000.00"),
        balance_check_ok=True,
        counterparty_key="hdfc",
        rule_tags=["EMI"],
    )
    cls1 = TransactionClassification(
        id=uuid.uuid4(),
        analysis_run_id=run.id,
        transaction_id=tx1.id,
        category="OPERATING_REVENUE",
        confidence=Decimal("0.980"),
        method="RULE",
    )

    with (
        patch("app.services.review_package.get_application_by_id", AsyncMock(return_value=app_row)),
        patch(
            "app.services.review_package.list_runs_for_application", AsyncMock(return_value=[run])
        ),
        patch(
            "app.services.review_package.list_submissions_for_application",
            AsyncMock(return_value=[sub]),
        ),
        patch("app.services.review_package.get_submission_by_id", AsyncMock(return_value=sub)),
        patch(
            "app.services.review_package.get_profile_by_id", AsyncMock(return_value=(prof, WC_SPEC))
        ),
        patch(
            "app.services.review_package.list_classified_transactions_page",
            AsyncMock(return_value=[(tx1, cls1), (tx2, None)]),
        ),
    ):
        page = await get_transactions_payload(
            AsyncMock(), application_id=app_row.id, reviewer=underwriter, limit=1
        )
        assert len(page["items"]) == 1
        assert page["next_cursor"] == "2026-06-01|1"
        assert page["items"][0]["category"] == "OPERATING_REVENUE"

        with pytest.raises(ValidationFailedError):
            await get_transactions_payload(
                AsyncMock(), application_id=app_row.id, reviewer=underwriter, cursor="not-a-cursor"
            )

    with pytest.raises(NotFoundError):
        await get_page_evidence_payload(
            AsyncMock(), application_id=app_row.id, reviewer=underwriter, page_number=0
        )


@pytest.mark.asyncio
async def test_submit_decision_enforces_sod_state_staleness_comments_and_enqueues():
    creator_id = uuid.uuid4()
    decider_id = uuid.uuid4()
    creator_uw = _reviewer(ReviewerRole.UNDERWRITER, rev_id=creator_id)
    decider_uw = _reviewer(ReviewerRole.UNDERWRITER, rev_id=decider_id)

    app_row = _application(created_by=creator_id, status=ApplicationStatus.IN_REVIEW)
    prof = _profile_row()
    sub = Submission(
        id=uuid.uuid4(),
        application_id=app_row.id,
        version_no=1,
        status="PROCESSED",
        set_checksum="d" * 64,
        file_count=1,
        page_count=2,
        uploaded_by=creator_id,
        created_at=datetime.now(UTC),
    )
    run = _run(app_id=app_row.id, sub_id=sub.id, prof_id=prof.id, risk_tier=3)

    # 1. D-024 SoD: application creator cannot decide.
    with patch(
        "app.services.decision_service.get_application_by_id_for_update",
        AsyncMock(return_value=app_row),
    ):
        with pytest.raises(ForbiddenError):
            await submit_decision(
                AsyncMock(),
                application_id=app_row.id,
                reviewer=creator_uw,
                decision=DecisionType.APPROVED,
                comments="self-approve",
                analysis_run_id=run.id,
            )

    # 2. Must be IN_REVIEW.
    app_draft = _application(created_by=creator_id, status=ApplicationStatus.DRAFT)
    with patch(
        "app.services.decision_service.get_application_by_id_for_update",
        AsyncMock(return_value=app_draft),
    ):
        with pytest.raises(InvalidStateError):
            await submit_decision(
                AsyncMock(),
                application_id=app_draft.id,
                reviewer=decider_uw,
                decision=DecisionType.APPROVED,
                comments="ok",
                analysis_run_id=run.id,
            )

    # 3. Stale run ID -> ERR_STALE_ANALYSIS (409).
    with (
        patch(
            "app.services.decision_service.get_application_by_id_for_update",
            AsyncMock(return_value=app_row),
        ),
        patch(
            "app.services.decision_service.list_submissions_for_application",
            AsyncMock(return_value=[sub]),
        ),
        patch(
            "app.services.decision_service.list_runs_for_application", AsyncMock(return_value=[run])
        ),
    ):
        with pytest.raises(StaleAnalysisError) as exc_stale:
            await submit_decision(
                AsyncMock(),
                application_id=app_row.id,
                reviewer=decider_uw,
                decision=DecisionType.APPROVED,
                comments="ok",
                analysis_run_id=uuid.uuid4(),
            )
        assert exc_stale.value.http_status == 409

    # 4. Tier 3 requires comments -> ERR_COMMENTS_REQUIRED (422).
    with (
        patch(
            "app.services.decision_service.get_application_by_id_for_update",
            AsyncMock(return_value=app_row),
        ),
        patch(
            "app.services.decision_service.list_submissions_for_application",
            AsyncMock(return_value=[sub]),
        ),
        patch(
            "app.services.decision_service.list_runs_for_application", AsyncMock(return_value=[run])
        ),
        patch(
            "app.services.decision_service.get_profile_by_id",
            AsyncMock(return_value=(prof, WC_SPEC)),
        ),
    ):
        with pytest.raises(CommentsRequiredError) as exc_comm:
            await submit_decision(
                AsyncMock(),
                application_id=app_row.id,
                reviewer=decider_uw,
                decision=DecisionType.APPROVED,
                comments="   ",
                analysis_run_id=run.id,
            )
        assert exc_comm.value.http_status == 422

    # 5. Valid submission enqueues Celery resume task with trimmed comments.
    with (
        patch(
            "app.services.decision_service.get_application_by_id_for_update",
            AsyncMock(return_value=app_row),
        ),
        patch(
            "app.services.decision_service.list_submissions_for_application",
            AsyncMock(return_value=[sub]),
        ),
        patch(
            "app.services.decision_service.list_runs_for_application", AsyncMock(return_value=[run])
        ),
        patch(
            "app.services.decision_service.get_profile_by_id",
            AsyncMock(return_value=(prof, WC_SPEC)),
        ),
        patch("app.services.decision_service.enqueue_decision_resume") as enqueue_mock,
    ):
        accepted = await submit_decision(
            AsyncMock(),
            application_id=app_row.id,
            reviewer=decider_uw,
            decision=DecisionType.APPROVED,
            comments="  Approved with Q2 notes.  ",
            analysis_run_id=run.id,
        )

    assert accepted == {
        "status": "ACCEPTED",
        "application_id": str(app_row.id),
        "expected_status": str(ApplicationStatus.REFERRED_FOR_SANCTION),
    }
    enqueue_mock.assert_called_once_with(
        run.id,
        {
            "decision": "APPROVED",
            "comments": "Approved with Q2 notes.",
            "reviewer_id": str(decider_id),
        },
    )


@pytest.mark.asyncio
async def test_record_decision_writes_final_memo_hash_and_enqueues_webhook():
    creator_id = uuid.uuid4()
    decider = _reviewer(ReviewerRole.UNDERWRITER)
    app_row = _application(created_by=creator_id, status=ApplicationStatus.IN_REVIEW)
    prof = _profile_row()
    run = _run(app_id=app_row.id, sub_id=uuid.uuid4(), prof_id=prof.id, risk_tier=2)
    final_memo = CreditMemo(
        id=uuid.uuid4(),
        application_id=app_row.id,
        analysis_run_id=run.id,
        decision_id=uuid.uuid4(),
        version=2,
        content_markdown="# Final",
        content_hash="f" * 64,
        prompt_version=None,
        generated_at=datetime.now(UTC),
    )

    nested_cm = AsyncMock()
    nested_cm.__aenter__ = AsyncMock(return_value=None)
    nested_cm.__aexit__ = AsyncMock(return_value=None)
    existing_result = SimpleNamespace(scalar_one_or_none=lambda: None)
    run_result = SimpleNamespace(scalar_one_or_none=lambda: run)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[existing_result, run_result])
    db.begin_nested = lambda: nested_cm
    db.add = lambda obj: None

    with (
        patch(
            "app.services.decision_service.get_application_by_id_for_update",
            AsyncMock(return_value=app_row),
        ),
        patch("app.services.decision_service.check_decider", AsyncMock(return_value=decider)),
        patch("app.services.decision_service.transition", AsyncMock(return_value=app_row)),
        patch(
            "app.services.review_package.generate_and_save_run_memo",
            AsyncMock(return_value=final_memo),
        ),
        patch("app.services.decision_service.get_submission_by_id", AsyncMock(return_value=None)),
        patch("app.services.decision_service._findings_digest", AsyncMock(return_value="digest")),
        patch("app.services.decision_service.append_event", AsyncMock()) as audit_mock,
        patch("app.services.decision_service.enqueue_status_webhook") as webhook_mock,
    ):
        dec = await record_decision(
            db,
            run.id,
            DecisionPayload(
                decision=DecisionType.REJECTED, comments="High risk", reviewer_id=decider.id
            ),
        )

    assert dec.resulting_status == str(ApplicationStatus.REJECTED)
    assert run.status == str(AnalysisRunStatus.COMPLETED)
    audit_kwargs = audit_mock.call_args.kwargs
    assert audit_kwargs["event_type"] == AuditEventType.DECISION_RECORDED
    assert audit_kwargs["payload"]["memo_hash"] == "f" * 64
    webhook_mock.assert_called_once_with(
        application_id=app_row.id,
        external_ref=app_row.external_ref,
        status=str(ApplicationStatus.REJECTED),
        risk_tier=2,
    )
