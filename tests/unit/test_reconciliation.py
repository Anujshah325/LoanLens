"""Unit tests for M09 reconciliation, Phase-1 codes (P1-10). Pure, no database.

For every code: a case that triggers it and one that doesn't, at the exact threshold
(thresholds are strict), plus severity escalation, citations, overrides and neutral wording.
"""

import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from app.domain.enums import DocumentType, MetricUnit, Severity, TxnCategory, TxnDirection
from app.engine.finding_templates import BANNED_WORDS, TEMPLATES, inr
from app.engine.inputs import ClassifiedTxn, Metric
from app.engine.policy import validate_profile
from app.engine.reconciliation import (
    ApplicantFacts,
    DocumentInfo,
    ObservedIdentity,
    ReconciliationInput,
    name_similarity,
    reconcile,
)

D = Decimal
PROFILE_PATH = Path(__file__).resolve().parents[2] / "policies/profiles/working_capital_small.yaml"
SPEC = validate_profile(yaml.safe_load(PROFILE_PATH.read_text(encoding="utf-8")), source="test")
BANK = uuid.uuid4()
APPLICANT = ApplicantFacts(
    "Sample Traders", "Ravi Kumar", D("100000"), D("10000"), "ZZABC1234D", "29ZZABC1234D1Z5"
)

# A healthy baseline: no finding fires.
BASE: dict[str, Decimal | None] = {
    "window_months": D("12"),
    "verified_monthly_revenue": D("100000"),
    "detected_emi_total": D("10000"),
    "existing_emi_total_used": D("10000"),
    "proposed_emi": D("20000"),
    "foir_ratio": D("0.30"),
    "non_operating_credit_ratio": D("0.10"),
    "cash_deposit_ratio": D("0.10"),
    "unclassified_credit_ratio": D("0.05"),
    "bounce_count": D("0"),
    "round_trip_count": D("0"),
    "round_trip_amount": D("0"),
    "negative_balance_days": D("0"),
    "average_daily_balance": D("90000"),
    "average_balance_to_emi_ratio": D("3"),
    "revenue_volatility_ratio": D("0.2"),
    "top_customer_concentration_ratio": D("0.3"),
    "balance_check_ok_ratio": D("1"),
}


def _txn(category, amount="10000", day=5, direction=TxnDirection.CREDIT, party="P"):
    return ClassifiedTxn(
        uuid.uuid4(),
        BANK,
        day,
        3,
        date(2026, 3, day),
        direction,
        D(amount),
        D("1"),
        category,
        party,
    )


def make(overrides=None, details=None, txns=(), documents=None, **extra) -> ReconciliationInput:
    values = {**BASE, **(overrides or {})}
    details = details or {}
    metrics = {
        k: Metric(k, v, MetricUnit.RATIO, details=details.get(k, {})) for k, v in values.items()
    }
    metrics["window_months"] = Metric(
        "window_months",
        values["window_months"],
        MetricUnit.MONTHS,
        details={
            "window_start": "2025-04-01",
            "window_end": "2026-03-31",
            **details.get("window_months", {}),
        },
    )
    docs = (
        documents
        if documents is not None
        else [
            DocumentInfo(
                BANK,
                uuid.uuid4(),
                DocumentType.BANK_STATEMENT,
                3,
                14,
                "EXTRACTED",
                DocumentType.BANK_STATEMENT,
                True,
                {"account_holder": "Sample Traders", "issues": []},
            )
        ]
    )
    return ReconciliationInput(APPLICANT, metrics, list(txns), docs, total_pages=14, **extra)


def codes(inp, spec=SPEC):
    return {f.code: f for f in reconcile(inp, spec)}


def test_healthy_baseline_raises_nothing():
    assert codes(make()) == {}


# --- metric threshold codes: (code, metric, value that fires, value at the threshold) --------

THRESHOLD_CASES = [
    ("FND_BANK_HIGH_NON_OPERATING_CREDITS", "non_operating_credit_ratio", "0.250001", "0.25"),
    ("FND_BANK_HIGH_CASH_DEPOSITS", "cash_deposit_ratio", "0.300001", "0.30"),
    ("FND_BANK_NEGATIVE_BALANCE_DAYS", "negative_balance_days", "6", "5"),
    ("FND_BANK_LOW_AVERAGE_BALANCE", "average_balance_to_emi_ratio", "1.49", "1.5"),
    ("FND_BANK_REVENUE_VOLATILITY", "revenue_volatility_ratio", "0.51", "0.5"),
    ("FND_BANK_CUSTOMER_CONCENTRATION", "top_customer_concentration_ratio", "0.51", "0.5"),
    ("FND_BANK_INSUFFICIENT_HISTORY", "window_months", "5", "6"),
    ("FND_POL_FOIR_EXCEEDED", "foir_ratio", "0.500001", "0.50"),
    ("FND_DOC_BALANCE_CHECK_FAILURES", "balance_check_ok_ratio", "0.979", "0.98"),
    ("FND_DOC_HIGH_UNCLASSIFIED", "unclassified_credit_ratio", "0.100001", "0.10"),
    ("FND_BANK_ROUND_TRIPPING", "round_trip_count", "1", "0"),
    ("FND_BANK_BOUNCES", "bounce_count", "1", "0"),
]


@pytest.mark.parametrize(("code", "metric", "fires", "boundary"), THRESHOLD_CASES)
def test_threshold_codes_are_strict(code, metric, fires, boundary):
    assert code in codes(make({metric: D(fires)}))
    assert code not in codes(make({metric: D(boundary)}))


@pytest.mark.parametrize(
    ("value", "severity"), [("1", Severity.MEDIUM), ("2", Severity.MEDIUM), ("3", Severity.HIGH)]
)
def test_bounce_severity_escalates(value, severity):
    assert codes(make({"bounce_count": D(value)}))["FND_BANK_BOUNCES"].severity == severity


@pytest.mark.parametrize(
    ("foir", "severity"),
    [("0.51", Severity.HIGH), ("0.70", Severity.HIGH), ("0.700001", Severity.CRITICAL)],
)
def test_foir_severity_escalates(foir, severity):
    assert codes(make({"foir_ratio": D(foir)}))["FND_POL_FOIR_EXCEEDED"].severity == severity


def test_income_not_computable_when_foir_missing():
    found = codes(make({"foir_ratio": None}, details={"foir_ratio": {"reason": "zero_income"}}))
    f = found["FND_POL_INCOME_NOT_COMPUTABLE"]
    assert f.severity == Severity.CRITICAL and "zero income" in f.description
    assert "FND_POL_FOIR_EXCEEDED" not in found


# --- declared vs proven --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("verified", "expected"),
    [
        ("85000", None),  # −15.0% exactly: not beyond the tolerance
        ("84999.99", Severity.HIGH),
        ("60000", Severity.HIGH),  # −40% exactly: not beyond the critical tolerance
        ("59999.99", Severity.CRITICAL),
    ],
)
def test_declared_revenue_mismatch(verified, expected):
    found = codes(make({"verified_monthly_revenue": D(verified)}))
    f = found.get("FND_REC_DECLARED_REVENUE_MISMATCH")
    assert (f.severity if f else None) == expected
    if f:
        assert f.values["declared"] == "100000"
        assert f.values["difference_pct"].startswith("-")
        assert "₹1,00,000.00" in f.description


def test_revenue_understated_is_informational_and_strict():
    assert "FND_REC_DECLARED_REVENUE_UNDERSTATED" not in codes(
        make({"verified_monthly_revenue": D("150000")})
    )
    f = codes(make({"verified_monthly_revenue": D("150001")}))[
        "FND_REC_DECLARED_REVENUE_UNDERSTATED"
    ]
    assert f.severity == Severity.LOW


def test_revenue_declared_as_zero():
    zero = ApplicantFacts("Sample Traders", "Ravi Kumar", D("0"), D("10000"))
    inp = make()
    inp = ReconciliationInput(zero, inp.metrics, [], inp.documents)
    f = codes(inp)["FND_REC_DECLARED_REVENUE_UNDERSTATED"]
    assert "difference_pct" not in f.values and "declared as zero" in f.description


@pytest.mark.parametrize(
    ("detected", "fires"),
    [
        ("12000", False),  # gap 2,000 = emi_abs exactly
        ("12001", True),  # > 2,000 and 20% > 10%
        ("10900", False),
    ],  # below both
)
def test_undisclosed_emi_needs_both_tolerances(detected, fires):
    series = {"series": [{"active": True, "transaction_ids": []}]}
    found = codes(make({"detected_emi_total": D(detected)}, details={"detected_emi_total": series}))
    assert ("FND_REC_UNDISCLOSED_EMI" in found) is fires


def test_undisclosed_emi_percentage_tolerance():
    big = ApplicantFacts("Sample Traders", "Ravi Kumar", D("100000"), D("50000"))
    inp = make({"detected_emi_total": D("54000")})  # +4,000 > 2,000 but only +8% < 10%
    assert "FND_REC_UNDISCLOSED_EMI" not in codes(
        ReconciliationInput(big, inp.metrics, [], inp.documents)
    )


def test_emi_finding_cites_the_series_transactions():
    t1, t2 = (
        _txn(TxnCategory.EMI_REPAYMENT, "25000", 5, TxnDirection.DEBIT),
        _txn(TxnCategory.EMI_REPAYMENT, "25000", 6, TxnDirection.DEBIT),
    )
    series = {
        "series": [
            {"active": True, "transaction_ids": [str(t1.id), str(t2.id)]},
            {"active": False, "transaction_ids": ["ignored"]},
        ]
    }
    f = codes(
        make(
            {"detected_emi_total": D("25000")},
            details={"detected_emi_total": series},
            txns=[t1, t2],
        )
    )["FND_REC_UNDISCLOSED_EMI"]
    assert {c.transaction_id for c in f.citations} == {t1.id, t2.id}
    assert all(c.page_number == 3 and c.document_id == BANK for c in f.citations)


# --- transaction-based banking codes -------------------------------------------------------


def test_owner_capital_threshold_is_inclusive_from_the_profile():
    at = _txn(TxnCategory.OWNER_CAPITAL, "100000")
    below = _txn(TxnCategory.OWNER_CAPITAL, "99999.99")
    assert "FND_BANK_OWNER_CAPITAL_AS_INFLOW" in codes(make(txns=[at]))
    assert "FND_BANK_OWNER_CAPITAL_AS_INFLOW" not in codes(make(txns=[below]))


def test_loan_disbursal_inflow_and_window():
    inside = _txn(TxnCategory.LOAN_DISBURSAL, "500000")
    outside = ClassifiedTxn(
        uuid.uuid4(),
        BANK,
        1,
        3,
        date(2024, 1, 1),
        TxnDirection.CREDIT,
        D("500000"),
        None,
        TxnCategory.LOAN_DISBURSAL,
    )
    assert (
        codes(make(txns=[inside]))["FND_BANK_LOAN_DISBURSAL_INFLOW"].citations[0].transaction_id
        == inside.id
    )
    assert "FND_BANK_LOAN_DISBURSAL_INFLOW" not in codes(make(txns=[outside]))


def test_non_operating_citations_are_largest_above_the_minimum():
    big = [_txn(TxnCategory.OWNER_CAPITAL, str(50000 + i), day=i + 1) for i in range(25)]
    small = _txn(TxnCategory.SELF_TRANSFER, "500")
    f = codes(make({"non_operating_credit_ratio": D("0.4")}, txns=[*big, small]))[
        "FND_BANK_HIGH_NON_OPERATING_CREDITS"
    ]
    assert len(f.citations) == 20 and small.id not in {c.transaction_id for c in f.citations}


def test_period_gap_issue_becomes_a_finding():
    doc = DocumentInfo(
        BANK,
        uuid.uuid4(),
        DocumentType.BANK_STATEMENT,
        3,
        14,
        "EXTRACTED",
        None,
        None,
        {
            "account_holder": "Sample Traders",
            "issues": [
                {"code": "PERIOD_GAP", "page_number": 9, "message": "17 days between statements."}
            ],
        },
    )
    f = codes(make(documents=[doc]))["FND_BANK_PERIOD_GAP"]
    assert f.citations[0].page_number == 9 and f.description == "17 days between statements."


# --- identity ------------------------------------------------------------------------------


def test_name_mismatch_uses_normalised_similarity():
    assert name_similarity("M/S SAMPLE TRADERS PVT LTD", "Sample Traders") == 1.0
    ok = codes(make())
    assert "FND_ID_NAME_MISMATCH" not in ok
    doc = DocumentInfo(
        BANK,
        uuid.uuid4(),
        DocumentType.BANK_STATEMENT,
        3,
        14,
        "EXTRACTED",
        None,
        None,
        {"account_holder": "Northwind Logistics", "issues": []},
    )
    f = codes(make(documents=[doc]))["FND_ID_NAME_MISMATCH"]
    assert f.citations[0].field == "account_holder"


def test_pan_and_gstin_mismatch_where_available():
    kyc = uuid.uuid4()
    same = [
        ObservedIdentity("PAN", "ZZABC1234D", kyc, 20),
        ObservedIdentity("GSTIN", "29ZZABC1234D1Z5", kyc, 20),
    ]
    assert not {"FND_ID_PAN_MISMATCH", "FND_ID_GSTIN_MISMATCH"} & set(codes(make(identities=same)))
    other = [ObservedIdentity("GSTIN", "27ZZXYZ9876Q1Z2", kyc, 21)]
    found = codes(make(identities=other))
    assert found["FND_ID_GSTIN_MISMATCH"].values["observed"] == "27ZZXYZ9876Q1Z2"
    assert found["FND_ID_PAN_MISMATCH"].values["observed"] == "ZZXYZ9876Q"  # GSTIN chars 3–12
    assert found["FND_ID_PAN_MISMATCH"].citations[0].page_number == 21


# --- completeness --------------------------------------------------------------------------


def test_missing_required_documents_use_profile_severity():
    found = reconcile(
        make(missing_required_documents=[DocumentType.GST_RETURN, DocumentType.ITR]), SPEC
    )
    missing = [
        (f.values["doc_type"], f.severity) for f in found if f.code == "FND_DOC_MISSING_REQUIRED"
    ]
    assert missing == [("GST_RETURN", Severity.HIGH), ("ITR", Severity.MEDIUM)]
    assert all(
        c.field == "manifest"
        for f in found
        for c in f.citations
        if f.code == "FND_DOC_MISSING_REQUIRED"
    )


@pytest.mark.parametrize(("unknown", "severity"), [([5], Severity.LOW), ([4, 5], Severity.MEDIUM)])
def test_unknown_pages_escalate_above_ten_percent(unknown, severity):
    # 14 pages: 1 page = 7.1% (LOW), 2 pages = 14.3% (MEDIUM)
    f = codes(make(unknown_page_numbers=unknown))["FND_DOC_UNKNOWN_PAGES"]
    assert f.severity == severity
    assert f.citations[0].document_id == BANK  # page 5 lies inside the bank document


def test_image_only_duplicate_and_invalid_files():
    dup, bad = uuid.uuid4(), uuid.uuid4()
    found = codes(
        make(
            image_only_page_numbers=[2],
            duplicate_file_ids=[dup],
            invalid_files=[(bad, "ERR_FILE_ENCRYPTED")],
        )
    )
    assert found["FND_DOC_IMAGE_ONLY_PAGES"].citations[0].field == "submission_pages"
    assert found["FND_DOC_DUPLICATE_FILE"].citations[0].file_id == dup
    assert found["FND_DOC_FILE_INVALID"].values["failure_code"] == "ERR_FILE_ENCRYPTED"


@pytest.mark.parametrize(
    ("mismatch", "severity"), [("WHOLE_FILE", Severity.HIGH), ("EXTRA_DOCUMENT", Severity.MEDIUM)]
)
def test_type_mismatch_severity_by_kind(mismatch, severity):
    doc = DocumentInfo(
        uuid.uuid4(),
        uuid.uuid4(),
        DocumentType.BANK_STATEMENT,
        1,
        2,
        "EXTRACTED",
        DocumentType.GST_RETURN,
        False,
        {"mismatch": mismatch, "account_holder": "Sample Traders", "issues": []},
    )
    assert codes(make(documents=[doc]))["FND_DOC_TYPE_MISMATCH"].severity == severity


@pytest.mark.parametrize(
    ("status", "code"),
    [("PARTIAL", "FND_DOC_EXTRACTION_PARTIAL"), ("FAILED", "FND_DOC_EXTRACTION_FAILED")],
)
def test_extraction_status_findings_cite_issue_pages(status, code):
    doc = DocumentInfo(
        BANK,
        uuid.uuid4(),
        DocumentType.BANK_STATEMENT,
        3,
        14,
        status,
        None,
        None,
        {
            "balance_ok_ratio": "0.85",
            "issues": [{"code": "BALANCE_CHECK_FAILED", "page_number": 7, "message": "x"}],
        },
    )
    f = codes(make(documents=[doc]))[code]
    assert [c.page_number for c in f.citations] == [7] and "85.0%" in f.description


# --- cross-cutting -------------------------------------------------------------------------


def test_every_finding_has_a_citation_and_string_values():
    inp = make(
        {
            "foir_ratio": D("0.9"),
            "bounce_count": D("4"),
            "window_months": D("3"),
            "non_operating_credit_ratio": D("0.5"),
        },
        missing_required_documents=[DocumentType.ITR],
        unknown_page_numbers=[99],
        image_only_page_numbers=[98],
    )
    found = reconcile(inp, SPEC)
    assert len(found) >= 6
    for f in found:
        assert f.citations and all(isinstance(v, str) for v in f.values.values())
        assert all(c.document_id or c.field for c in f.citations)


def test_profile_severity_overrides_apply():
    spec = SPEC.model_copy(
        update={"severity_overrides": {"FND_BANK_REVENUE_VOLATILITY": Severity.HIGH}}
    )
    f = codes(make({"revenue_volatility_ratio": D("0.9")}), spec)["FND_BANK_REVENUE_VOLATILITY"]
    assert f.severity == Severity.HIGH


def test_templates_use_neutral_language():
    for code, (title, text) in TEMPLATES.items():
        lowered = f"{title} {text}".lower()
        assert not any(word in lowered for word in BANNED_WORDS), code


def test_inr_uses_indian_grouping():
    assert inr(D("500000")) == "₹5,00,000.00"
    assert inr(D("12345678.9")) == "₹1,23,45,678.90"
    assert inr(D("-999.5")) == "-₹999.50"
