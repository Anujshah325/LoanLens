"""Unit tests for pure domain enums and Pydantic models (P1-01)."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.domain.enums import (
    ActorType,
    AnalysisRunStatus,
    ApplicationStatus,
    AuditEventType,
    AuditorOpinion,
    BureauAccountStatus,
    ClassificationMethod,
    DecisionType,
    DocumentType,
    ExtractionStatus,
    FindingCategory,
    FindingSource,
    GstReturnType,
    IdentityType,
    MetricUnit,
    ReviewerRole,
    Severity,
    SubmissionFileStatus,
    SubmissionStatus,
    TextMethod,
    TxnCategory,
    TxnDirection,
)
from app.domain.models import (
    BankTransactionDomain,
    Citation,
    FindingValues,
    LoanApplicationCreate,
    LoanApplicationDomain,
)


def test_enums_have_expected_string_values():
    assert ApplicationStatus.REFERRED_FOR_SANCTION == "REFERRED_FOR_SANCTION"
    assert ReviewerRole.UNDERWRITER == "UNDERWRITER"
    assert SubmissionStatus.SUPERSEDED == "SUPERSEDED"
    assert AnalysisRunStatus.AWAITING_DECISION == "AWAITING_DECISION"
    assert DocumentType.BANK_STATEMENT == "BANK_STATEMENT"
    assert ClassificationMethod.DECLARED == "DECLARED"
    assert TextMethod.LLM_VISION == "LLM_VISION"
    assert SubmissionFileStatus.VALID == "VALID"
    assert ExtractionStatus.PARTIAL == "PARTIAL"
    assert TxnDirection.CREDIT == "CREDIT"
    assert TxnCategory.OPERATING_REVENUE == "OPERATING_REVENUE"
    assert Severity.CRITICAL == "CRITICAL"
    assert FindingSource.RULE == "RULE"
    assert DecisionType.APPROVED == "APPROVED"
    assert AuditorOpinion.UNQUALIFIED == "UNQUALIFIED"
    assert GstReturnType.GSTR3B == "GSTR3B"
    assert BureauAccountStatus.WRITTEN_OFF == "WRITTEN_OFF"
    assert IdentityType.GSTIN == "GSTIN"
    assert MetricUnit.INR == "INR"
    assert FindingCategory.DECLARED_VS_PROVEN == "DECLARED_VS_PROVEN"
    assert ActorType.REVIEWER == "REVIEWER"
    assert AuditEventType.DECISION_RECORDED == "DECISION_RECORDED"


def test_loan_application_create_validates_pan_gstin_and_extra_fields():
    app_in = LoanApplicationCreate(
        external_ref="LOS-2026-1",
        policy_profile_key="working_capital_small",
        business_name="Synthetic Traders",
        applicant_name="Synthetic Owner",
        declared_pan="abcde1234f",
        declared_gstin="27abcde1234f1z5",
        requested_amount=Decimal("1500000.00"),
        requested_tenure_months=24,
        requested_interest_rate_annual=Decimal("0.165000"),
        declared_monthly_revenue=Decimal("500000.00"),
    )
    assert app_in.declared_pan == "ABCDE1234F"
    assert app_in.declared_gstin == "27ABCDE1234F1Z5"
    assert app_in.declared_existing_emi_total == Decimal("0")

    with pytest.raises(ValidationError):
        LoanApplicationCreate(
            policy_profile_key="wc",
            business_name="X",
            applicant_name="Y",
            declared_pan="BADPAN",
            requested_amount=Decimal("100.00"),
            requested_tenure_months=12,
            declared_monthly_revenue=Decimal("0"),
        )

    with pytest.raises(ValidationError):
        LoanApplicationCreate(
            policy_profile_key="wc",
            business_name="X",
            applicant_name="Y",
            requested_amount=Decimal("100.00"),
            requested_tenure_months=12,
            declared_monthly_revenue=Decimal("0"),
            unknown_field="forbid",
        )


def test_citation_and_finding_values_forbid_extra_and_enforce_page_ge_1():
    c = Citation(
        document_id=uuid.uuid4(),
        page_number=1,
        field="declared_monthly_revenue",
        quote="Total credits INR 3,12,450.75",
    )
    assert c.page_number == 1

    with pytest.raises(ValidationError):
        Citation(document_id=uuid.uuid4(), page_number=0)

    fv = FindingValues(declared="500000.00", observed="312450.75")
    assert fv.declared == "500000.00"


def test_domain_models_from_attributes_preserve_decimals():
    now = datetime.now(UTC)
    app_dom = LoanApplicationDomain(
        id=uuid.uuid4(),
        external_ref=None,
        policy_profile_key="working_capital_small",
        status=ApplicationStatus.DRAFT,
        business_name="Synthetic Traders",
        applicant_name="Synthetic Owner",
        requested_amount=Decimal("1500000.00"),
        requested_tenure_months=24,
        declared_monthly_revenue=Decimal("500000.00"),
        declared_existing_emi_total=Decimal("25000.00"),
        created_by=uuid.uuid4(),
        created_at=now,
        updated_at=now,
    )
    assert isinstance(app_dom.requested_amount, Decimal)

    txn = BankTransactionDomain(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        submission_id=uuid.uuid4(),
        row_index=1,
        page_number=1,
        txn_date=date(2026, 4, 1),
        narration="NEFT-CLIENT-01",
        direction=TxnDirection.CREDIT,
        amount=Decimal("45000.00"),
        balance=Decimal("145000.00"),
        balance_check_ok=True,
        rule_tags=["NEFT"],
    )
    assert txn.amount == Decimal("45000.00")


# --- M03 §4.1 input rules (added in P1-01 review) ---------------------------------

_BASE_APP = {
    "policy_profile_key": "working_capital_small",
    "business_name": "Synthetic Traders",
    "applicant_name": "Synthetic Person",
    "requested_amount": "1500000.00",
    "requested_tenure_months": 24,
    "declared_monthly_revenue": "500000.00",
}


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("float money is rejected", {"requested_amount": 1500000.5}),
        ("more than 2 decimals is rejected", {"requested_amount": "1500000.555"}),
        ("rate given as a percentage is rejected", {"requested_interest_rate_annual": "16.5"}),
        ("rate of exactly 1 is rejected", {"requested_interest_rate_annual": "1"}),
        ("float rate is rejected", {"requested_interest_rate_annual": 0.165}),
        (
            "PAN that does not match GSTIN is rejected",
            {"declared_pan": "ABCDE1234F", "declared_gstin": "27ZZZZZ9999Z1Z5"},
        ),
        ("whitespace-only business name is rejected", {"business_name": "   "}),
    ],
)
def test_loan_application_create_rejects_invalid_inputs(label, overrides):
    with pytest.raises(ValidationError):
        LoanApplicationCreate(**{**_BASE_APP, **overrides})


def test_loan_application_create_accepts_valid_edge_inputs():
    app = LoanApplicationCreate(
        **{
            **_BASE_APP,
            "requested_amount": 150000,  # int is exact, allowed
            "requested_interest_rate_annual": "0.165000",
            "declared_pan": " abcde1234f ",
            "declared_gstin": "27abcde1234f1z5",
            "business_name": "  Synthetic Traders  ",
        }
    )
    assert app.requested_amount == Decimal("150000")
    assert app.requested_interest_rate_annual == Decimal("0.165000")
    assert app.declared_pan == "ABCDE1234F"
    assert app.declared_gstin == "27ABCDE1234F1Z5"
    assert app.business_name == "Synthetic Traders"
