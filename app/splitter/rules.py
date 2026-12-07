"""
app/splitter/rules.py
---------------------
Deterministic page classifier (M05 §4.2). Each document type has weighted signals; a page's type
is the best-scoring type if score >= 3 and it leads the runner-up by >= 2. Otherwise the page is
"unclear" and may go to the LLM fallback. Confidence = min(0.99, 0.5 + 0.1 * score).

All patterns live in `SIGNALS` so they are easy to extend; matched signal names are recorded.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from app.domain.enums import DocumentType

STRONG = 3
SUPPORTING = 1
MIN_SCORE = 3
MIN_LEAD = 2
_Q = Decimal("0.001")

# --- reusable patterns ---------------------------------------------------------------------

IFSC_RE = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")  # case-sensitive on raw text
PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
GSTIN_RE = re.compile(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
UDYAM_RE = re.compile(r"\bUDYAM-[A-Z]{2}-[0-9]{2}-[0-9]{7}\b", re.IGNORECASE)

_DATE = (
    r"(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"  # 03/10/2025, 03-10-25
    r"|\d{1,2}[- ][A-Za-z]{3}[- ]\d{2,4}"  # 03-Oct-2025, 03 Oct 25
    r"|\d{4}-\d{2}-\d{2})"  # 2025-10-03
)
_AMOUNT_RE = re.compile(r"\d{1,3}(?:,\d{2,3})+\.\d{2}|\d+\.\d{2}")
_ROW_START_RE = re.compile(rf"^\s*{_DATE}\b")
_HEADER_GROUPS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:date|dt)\b"),
    re.compile(r"\b(?:narration|particulars|description|details|remarks)\b"),
    re.compile(r"\b(?:debit|withdrawals?|dr)\b"),
    re.compile(r"\b(?:credit|deposits?|cr)\b"),
    re.compile(r"\bbalance\b"),
)


@dataclass(frozen=True)
class PageInput:
    """Pre-computed views of one page's text."""

    raw: str  # original text (case preserved) for ID patterns
    norm: str  # lower-case, whitespace collapsed
    lines: tuple[str, ...]  # lower-case lines, whitespace collapsed, empty lines dropped


def prepare(text: str) -> PageInput:
    lines = tuple(
        " ".join(line.split()).lower() for line in text.splitlines() if line.strip()
    )
    return PageInput(raw=text, norm=" ".join(text.split()).lower(), lines=lines)


def _phrase(pattern: str) -> Callable[[PageInput], bool]:
    rx = re.compile(pattern)
    return lambda p: rx.search(p.norm) is not None


def _raw(rx: re.Pattern[str]) -> Callable[[PageInput], bool]:
    return lambda p: rx.search(p.raw) is not None


def _all(*patterns: str) -> Callable[[PageInput], bool]:
    rxs = [re.compile(x) for x in patterns]
    return lambda p: all(rx.search(p.norm) for rx in rxs)


def _bank_header_line(p: PageInput) -> bool:
    """A table header line naming >= 3 of: date, narration, debit, credit, balance. Lines that
    contain amounts are transaction rows, not headers (narrations often contain 'CR'/'DR')."""
    for line in p.lines:
        if _AMOUNT_RE.search(line):
            continue
        if sum(1 for g in _HEADER_GROUPS if g.search(line)) >= 3:
            return True
    return False


def _transaction_rows(p: PageInput, minimum: int = 5) -> bool:
    """>= `minimum` lines that start with a date and carry >= 2 amounts."""
    count = 0
    for line in p.lines:
        if _ROW_START_RE.match(line) and len(_AMOUNT_RE.findall(line)) >= 2:
            count += 1
            if count >= minimum:
                return True
    return False


@dataclass(frozen=True)
class Signal:
    name: str
    weight: int
    test: Callable[[PageInput], bool]


SIGNALS: dict[DocumentType, list[Signal]] = {
    DocumentType.BANK_STATEMENT: [
        Signal("statement_of_account", STRONG, _phrase(r"statement of account")),
        Signal("transaction_header_row", STRONG, _bank_header_line),
        Signal("ifsc", SUPPORTING, _raw(IFSC_RE)),
        Signal("opening_balance", SUPPORTING, _phrase(r"opening balance")),
        Signal("closing_balance", SUPPORTING, _phrase(r"closing balance")),
        Signal("account_no", SUPPORTING, _phrase(r"\b(?:a/c|account)\s*(?:no|number)\b")),
        Signal("transaction_rows", SUPPORTING, _transaction_rows),
    ],
    DocumentType.GST_RETURN: [
        Signal("gstr_form", STRONG, _phrase(r"\bgstr\s*-?\s*(?:3b|1)\b|\bform gstr")),
        Signal("gstin", SUPPORTING, _raw(GSTIN_RE)),
        Signal("outward_taxable_supplies", SUPPORTING, _phrase(r"outward taxable supplies")),
        Signal("integrated_tax", SUPPORTING, _phrase(r"integrated tax")),
        Signal("central_tax", SUPPORTING, _phrase(r"central tax")),
        Signal("state_ut_tax", SUPPORTING, _phrase(r"state\s*/\s*ut tax")),
        Signal("return_period", SUPPORTING, _phrase(r"return period")),
    ],
    DocumentType.ITR: [
        Signal("indian_income_tax_return", STRONG, _phrase(r"indian income tax return")),
        Signal("itr_form", STRONG, _phrase(r"\bitr\s*-?\s*(?:3|4|v)\b")),
        Signal("acknowledgement_ay", STRONG, _all(r"acknowledg", r"assessment year")),
        Signal("pan", SUPPORTING, _raw(PAN_RE)),
        Signal("gross_total_income", SUPPORTING, _phrase(r"gross total income")),
        Signal("total_income", SUPPORTING, _phrase(r"\btotal income")),
        Signal("assessment_year_value", SUPPORTING, _phrase(r"assessment year\s*20\d\d-\d\d")),
    ],
    DocumentType.FINANCIAL_STATEMENT: [
        Signal("balance_sheet_as_at", STRONG, _phrase(r"balance sheet as at")),
        Signal("profit_and_loss", STRONG, _phrase(r"statement of profit (?:and|&) loss")),
        Signal("auditor_report", STRONG, _phrase(r"independent auditor['’]?s report")),
        Signal("notes_to_accounts", SUPPORTING, _phrase(r"notes to (?:the )?accounts")),
        Signal("share_capital", SUPPORTING, _phrase(r"share capital")),
        Signal("reserves_and_surplus", SUPPORTING, _phrase(r"reserves (?:and|&) surplus")),
        Signal("revenue_from_operations", SUPPORTING, _phrase(r"revenue from operations")),
        Signal("depreciation", SUPPORTING, _phrase(r"depreciation")),
    ],
    DocumentType.BUREAU_REPORT: [
        Signal(
            "bureau_credit_report",
            STRONG,
            _all(r"\b(?:cibil|crif|experian|equifax)\b", r"credit (?:report|score)"),
        ),
        Signal("dpd", SUPPORTING, _phrase(r"\bdpd\b")),
        Signal("account_status", SUPPORTING, _phrase(r"account status")),
        Signal("enquiries", SUPPORTING, _phrase(r"\benquir(?:y|ies)\b")),
        Signal("sanctioned_amount", SUPPORTING, _phrase(r"sanctioned amount")),
        Signal("overdue", SUPPORTING, _phrase(r"\boverdue\b")),
    ],
    DocumentType.KYC: [
        Signal("pan_card", STRONG, _phrase(r"permanent account number")),
        Signal("udyam_certificate", STRONG, _phrase(r"udyam registration certificate")),
        Signal("gst_registration_certificate", STRONG, _phrase(r"certificate of registration")),
        Signal("pan", SUPPORTING, _raw(PAN_RE)),
        Signal("gstin", SUPPORTING, _raw(GSTIN_RE)),
        Signal("udyam_number", SUPPORTING, _raw(UDYAM_RE)),
        Signal("date_of_incorporation", SUPPORTING, _phrase(r"date of incorporation")),
    ],
    DocumentType.LOAN_STATEMENT: [
        Signal("loan_account_statement", STRONG, _phrase(r"loan account statement")),
        Signal("repayment_schedule", STRONG, _phrase(r"repayment schedule")),
        Signal("amortization_schedule", STRONG, _phrase(r"amorti[sz]ation schedule")),
        Signal("emi", SUPPORTING, _phrase(r"\bemi\b")),
        Signal("principal_outstanding", SUPPORTING, _phrase(r"principal outstanding")),
        Signal("rate_of_interest", SUPPORTING, _phrase(r"rate of interest")),
        Signal("loan_account_no", SUPPORTING, _phrase(r"loan (?:a/c|account) (?:no|number)")),
    ],
    DocumentType.APPLICATION_FORM: [
        Signal("loan_application_form", STRONG, _phrase(r"loan application form")),
        Signal("declared", SUPPORTING, _phrase(r"\bdeclared\b")),
        Signal("requested_amount", SUPPORTING, _phrase(r"requested (?:loan )?amount")),
        Signal("loan_purpose", SUPPORTING, _phrase(r"purpose of (?:the )?loan|loan purpose")),
    ],
}


@dataclass(frozen=True)
class RuleResult:
    """`doc_type` is None when the page is unclear."""

    doc_type: DocumentType | None
    confidence: Decimal
    score: int
    matched: tuple[str, ...]
    scores: dict[str, int]


def rule_confidence(score: int) -> Decimal:
    return min(Decimal("0.99"), Decimal("0.5") + Decimal("0.1") * score).quantize(_Q)


def classify_text(text: str) -> RuleResult:
    """Classify one page's text with the rules only."""
    page = prepare(text)
    scores: dict[DocumentType, int] = {}
    matched: dict[DocumentType, list[str]] = {}
    for doc_type, signals in SIGNALS.items():
        hits = [s for s in signals if s.test(page)]
        scores[doc_type] = sum(s.weight for s in hits)
        matched[doc_type] = [s.name for s in hits]

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    (best, best_score), (_, second_score) = ranked[0], ranked[1]
    nonzero = {str(t): s for t, s in ranked if s > 0}
    if best_score >= MIN_SCORE and best_score - second_score >= MIN_LEAD:
        return RuleResult(
            best, rule_confidence(best_score), best_score, tuple(matched[best]), nonzero
        )
    return RuleResult(None, Decimal("0.000"), best_score, (), nonzero)
