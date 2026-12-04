"""Unit tests for deterministic Credit Review Memo v1 (app/services/memo.py) — M13, P1-12."""

import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from app.repositories.analysis_repo import AnalysisMetric, AnalysisRun, Finding
from app.repositories.applications_repo import LoanApplication
from app.repositories.decisions_repo import CreditMemo, Decision
from app.repositories.policies_repo import PolicyProfile
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import Submission
from app.services.memo import (
    MemoContext,
    format_inr,
    format_pct,
    hash_memo_markdown,
    persist_credit_memo,
    render_credit_memo_markdown,
)


def _sample_context(*, with_decision: bool = False) -> MemoContext:
    now = datetime(2026, 12, 4, 10, 30, 0, tzinfo=UTC)
    app_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    sub_id = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    prof_id = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
    run_id = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
    rev_id = uuid.UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")

    application = LoanApplication(
        id=app_id,
        external_ref="APP-2026-0042",
        policy_profile_key="working_capital_small",
        status="REFERRED_FOR_SANCTION" if with_decision else "IN_REVIEW",
        business_name="Shree Ganesh Traders | Unit 1",
        applicant_name="Ramesh Kumar",
        declared_pan="ABCDE1234F",
        declared_gstin="27ABCDE1234F1Z5",
        requested_amount=Decimal("1500000.00"),
        requested_tenure_months=24,
        requested_interest_rate_annual=Decimal("0.180000"),
        declared_monthly_revenue=Decimal("500000.00"),
        declared_annual_turnover=Decimal("6000000.00"),
        declared_existing_emi_total=Decimal("25000.00"),
        loan_purpose="Working capital",
        created_by=uuid.uuid4(),
        created_at=now,
        updated_at=now,
        submitted_at=now,
        decided_at=now if with_decision else None,
    )
    run = AnalysisRun(
        id=run_id,
        application_id=app_id,
        submission_id=sub_id,
        thread_id=f"run:{run_id}",
        status="COMPLETED" if with_decision else "AWAITING_DECISION",
        policy_profile_id=prof_id,
        prompt_versions={"splitter": "v1", "classifier": "v1"},
        llm_provider="openai",
        llm_model="gpt-4o",
        risk_tier=3,
        tier_reasons=[{"source": "FINDING", "ref": "CRITICAL_OR_HIGH_RULE", "tier": 3}],
        started_at=now,
        awaiting_decision_at=now,
        completed_at=now if with_decision else None,
    )
    profile = PolicyProfile(
        id=prof_id,
        profile_key="working_capital_small",
        version="1.0.0",
        name="Working capital small",
        content={},
        content_hash="f" * 64,
        is_active=True,
        loaded_at=now,
    )
    submission = Submission(
        id=sub_id,
        application_id=app_id,
        version_no=1,
        status="PROCESSED",
        set_checksum="1234567890abcdef" * 4,
        file_count=1,
        page_count=14,
        failure_code=None,
        failure_message=None,
        uploaded_by=uuid.uuid4(),
        created_at=now,
        received_at=now,
        processed_at=now,
    )
    metrics = [
        AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            metric_key="window_months",
            period=None,
            value=Decimal("12.000000"),
            unit="MONTHS",
            details={},
        ),
        AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            metric_key="verified_monthly_revenue",
            period=None,
            value=Decimal("420000.000000"),
            unit="INR",
            details={},
        ),
        AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            metric_key="detected_emi_total",
            period=None,
            value=Decimal("45000.000000"),
            unit="INR",
            details={},
        ),
        AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            metric_key="foir_ratio",
            period=None,
            value=Decimal("0.426000"),
            unit="RATIO",
            details={},
        ),
        AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            metric_key="verified_monthly_revenue",
            period="2026-06",
            value=Decimal("410000.000000"),
            unit="INR",
            details={},
        ),
    ]
    findings = [
        Finding(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            code="FND_BOUNCE_LOW",
            category="BANKING_BEHAVIOUR",
            severity="LOW",
            source="RULE",
            title="Minor fee reversal observed",
            description="Single bank charge reversal detected.",
            citations=[{"transaction_id": "99999999-8888-7777-6666-555555555555"}],
            values={},
            policy_rule_id=None,
            confidence=None,
            created_at=now,
        ),
        Finding(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            code="FND_DECLARED_REV_GAP",
            category="DECLARED_VS_PROVEN",
            severity="CRITICAL",
            source="RULE",
            title="Verified revenue below declared baseline",
            description="Verified monthly revenue is 16.0% lower than declared.",
            citations=[
                {"page_number": 4},
                {"transaction_id": "11111111-2222-3333-4444-555555555555"},
            ],
            values={"declared": "500000.00", "verified": "420000.00"},
            policy_rule_id="tolerances.declared_revenue_pct",
            confidence=None,
            created_at=now,
        ),
    ]
    decision = (
        Decision(
            id=uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
            application_id=app_id,
            analysis_run_id=run_id,
            decision="APPROVED",
            comments="Revenue seasonal dip explained by Q2 inventory restock.",
            reviewer_id=rev_id,
            decided_at=now,
            resulting_status="REFERRED_FOR_SANCTION",
        )
        if with_decision
        else None
    )
    decider = (
        Reviewer(
            id=rev_id,
            display_name="Priya Sharma",
            email="priya@example.com",
            role="UNDERWRITER",
            api_key_prefix="ll_priya_key",
            api_key_hash="0" * 64,
            is_active=True,
            created_at=now,
        )
        if with_decision
        else None
    )
    return MemoContext(
        application=application,
        analysis_run=run,
        policy_profile=profile,
        submission=submission,
        metrics=metrics,
        findings=findings,
        manifest_entries=[
            {
                "doc_type": "BANK_STATEMENT",
                "source_filename": "hdfc | march.pdf",
                "page_start": 1,
                "page_end": 12,
                "text_method": "PDF_TEXT",
                "extraction_status": "EXTRACTED",
            }
        ],
        missing_required_documents=["ITR"],
        unknown_page_numbers=[13],
        image_only_page_numbers=[14],
        decision=decision,
        decider=decider,
        generated_at=now,
    )


def test_indian_inr_and_percentage_decimal_formatting():
    assert format_inr(None) == "Not computable"
    assert format_inr(Decimal("0")) == "₹0.00"
    assert format_inr(Decimal("500.5")) == "₹500.50"
    assert format_inr(Decimal("1250000")) == "₹12,50,000.00"
    assert format_inr(Decimal("10000000.25")) == "₹1,00,00,000.25"
    assert format_inr(Decimal("-80000.00")) == "-₹80,000.00"

    assert format_pct(None) == "Not computable"
    assert format_pct(Decimal("0.4264")) == "42.6%"
    assert format_pct(Decimal("0.4265")) == "42.7%"


def test_render_draft_memo_is_deterministic_and_preserves_order_and_citations():
    ctx = _sample_context(with_decision=False)
    md1 = render_credit_memo_markdown(ctx)
    md2 = render_credit_memo_markdown(ctx)

    assert md1 == md2
    assert hash_memo_markdown(md1) == hash_memo_markdown(md2)

    assert "# Credit Review Memo — Shree Ganesh Traders \\| Unit 1" in md1
    assert "Pending human underwriter decision" in md1
    assert "| Monthly Revenue | ₹5,00,000.00 | ₹4,20,000.00 | -₹80,000.00 |" in md1
    assert "| Existing Monthly EMIs | ₹25,000.00 | ₹45,000.00 | ₹20,000.00 |" in md1
    assert "| FOIR Ratio | 42.6% (0.426000) |" in md1

    # CRITICAL section must precede LOW section, with citations preserved.
    assert md1.index("### CRITICAL") < md1.index("### LOW")
    assert "Evidence: p.4; txn 11111111" in md1
    assert "Evidence: txn 99999999" in md1

    # Escaped pipe in filename + completeness callouts.
    assert "hdfc \\| march.pdf" in md1
    assert "**Missing required documents:** ITR" in md1
    assert "**Unclassified pages (UNKNOWN):** p.13" in md1
    assert "**Image-only pages:** p.14" in md1
    assert "LLM runtime: `openai / gpt-4o`" in md1

    # Every currency token rendered in the memo must strictly come from inputs or exact diffs.
    currency_tokens = re.findall(r"-?₹[0-9,]+\.[0-9]{2}", md1)
    assert set(currency_tokens) == {
        "₹5,00,000.00",
        "₹4,20,000.00",
        "-₹80,000.00",
        "₹25,000.00",
        "₹45,000.00",
        "₹20,000.00",
        "₹60,00,000.00",
    }


def test_render_final_memo_includes_human_outcome_and_rejection_variant():
    approved_md = render_credit_memo_markdown(_sample_context(with_decision=True))
    assert (
        "APPROVED -> Referred for sanction by Priya Sharma on 2026-12-04 10:30 UTC" in approved_md
    )
    assert "Revenue seasonal dip explained by Q2 inventory restock." in approved_md

    rejected_ctx = _sample_context(with_decision=True)
    assert rejected_ctx.decision is not None
    rejected_ctx.decision.decision = "REJECTED"
    rejected_md = render_credit_memo_markdown(rejected_ctx)
    assert "REJECTED -> Application rejected by Priya Sharma on 2026-12-04 10:30 UTC" in rejected_md


@pytest.mark.asyncio
async def test_persist_credit_memo_increments_version_and_computes_hash():
    ctx_draft = _sample_context(with_decision=False)
    db = AsyncMock()
    existing_v1 = CreditMemo(
        id=uuid.uuid4(),
        application_id=ctx_draft.application.id,
        analysis_run_id=ctx_draft.analysis_run.id,
        decision_id=None,
        version=1,
        content_markdown="draft",
        content_hash="a" * 64,
        prompt_version=None,
        generated_at=ctx_draft.generated_at,
    )

    with (
        patch(
            "app.services.memo.get_latest_memo_for_run",
            AsyncMock(side_effect=[None, existing_v1]),
        ),
        patch(
            "app.services.memo.insert_credit_memo",
            AsyncMock(side_effect=lambda _db, row: row),
        ) as insert_mock,
    ):
        v1 = await persist_credit_memo(db, ctx=ctx_draft, decision_id=None)
        ctx_final = _sample_context(with_decision=True)
        assert ctx_final.decision is not None
        v2 = await persist_credit_memo(db, ctx=ctx_final, decision_id=ctx_final.decision.id)

    assert v1.version == 1
    assert v1.decision_id is None
    assert v1.content_hash == hash_memo_markdown(v1.content_markdown)
    assert v2.version == 2
    assert v2.decision_id == ctx_final.decision.id
    assert insert_mock.await_count == 2
