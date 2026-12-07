"""
app/engine/finding_templates.py
-------------------------------
Neutral (R-15) titles and description templates for rule findings (M09 §6). Values are inserted
by code; descriptions show rupees with Indian grouping, `values` keep plain strings.
"""

from decimal import Decimal

# Words findings must never contain (R-15).
BANNED_WORDS = ("fraud", "fraudulent", "fake", "cheat", "scam", "forged", "lying", "liar")

TEMPLATES: dict[str, tuple[str, str]] = {
    "FND_REC_DECLARED_REVENUE_MISMATCH": (
        "Verified revenue below declared revenue",
        "Declared monthly revenue is {declared}. Operating credits in bank statements average "
        "{observed} per month over {window_months} months ({difference_pct}%), beyond the "
        "{tolerance}% tolerance.",
    ),
    "FND_REC_DECLARED_REVENUE_UNDERSTATED": (
        "Verified revenue well above declared revenue",
        "Declared monthly revenue is {declared}. Operating credits average {observed} per month "
        "over {window_months} months ({difference_pct}%). Informational: declared figures may be "
        "out of date.",
    ),
    "FND_REC_UNDISCLOSED_EMI": (
        "Loan repayments above declared EMI",
        "Declared existing EMI is {declared} per month. Recurring loan repayments in bank "
        "statements total {observed} per month ({series_count} series).",
    ),
    "FND_BANK_HIGH_NON_OPERATING_CREDITS": (
        "High share of non-operating credits",
        "Non-operating credits (owner capital, loans, transfers, refunds, other) are "
        "{observed_pct}% of all credits, above the {limit_pct}% limit.",
    ),
    "FND_BANK_OWNER_CAPITAL_AS_INFLOW": (
        "Owner capital credited to the account",
        "{count} owner-capital credit(s) of at least {threshold}, totalling {total}. These are "
        "not counted as revenue.",
    ),
    "FND_BANK_LOAN_DISBURSAL_INFLOW": (
        "Loan disbursal credited to the account",
        "{count} loan disbursal credit(s) totalling {total} in the analysis window. These are "
        "not counted as revenue.",
    ),
    "FND_BANK_HIGH_CASH_DEPOSITS": (
        "High share of cash deposits",
        "Cash deposits are {observed_pct}% of all credits, above the {limit_pct}% limit.",
    ),
    "FND_BANK_BOUNCES": (
        "Returned instruments in the bank statements",
        "{count} returned cheque/mandate transaction(s) in the analysis window.",
    ),
    "FND_BANK_ROUND_TRIPPING": (
        "Funds credited and debited back within days",
        "{count} pair(s) of similar credits and debits with the same counterparty within "
        "{days} days, totalling {total}.",
    ),
    "FND_BANK_NEGATIVE_BALANCE_DAYS": (
        "Account overdrawn on several days",
        "End-of-day balance was negative on {count} day(s), above the limit of {limit}.",
    ),
    "FND_BANK_LOW_AVERAGE_BALANCE": (
        "Low average balance compared with EMIs",
        "Average daily balance {observed} is {ratio} times the monthly EMI burden "
        "({emi_total}), below the {limit} minimum.",
    ),
    "FND_BANK_REVENUE_VOLATILITY": (
        "Volatile monthly revenue",
        "Monthly operating credits vary by {observed} (coefficient of variation), above the "
        "{limit} limit.",
    ),
    "FND_BANK_CUSTOMER_CONCENTRATION": (
        "Revenue concentrated on one customer",
        "The largest customer accounts for {observed_pct}% of operating credits, above the "
        "{limit_pct}% limit.",
    ),
    "FND_BANK_INSUFFICIENT_HISTORY": (
        "Bank history shorter than required",
        "Bank statements cover {observed} full month(s); the policy requires at least {limit}.",
    ),
    "FND_BANK_PERIOD_GAP": (
        "Gap between bank statements",
        "{message}",
    ),
    "FND_POL_FOIR_EXCEEDED": (
        "FOIR above policy limit",
        "Fixed obligations ({obligations} per month, existing + proposed EMI) are "
        "{observed_pct}% of the income basis {income}, above the {limit_pct}% limit.",
    ),
    "FND_POL_INCOME_NOT_COMPUTABLE": (
        "Income could not be computed",
        "No verifiable operating income was found ({reason}), so FOIR cannot be computed.",
    ),
    "FND_ID_PAN_MISMATCH": (
        "PAN in documents differs from declared PAN",
        "A document shows PAN {observed}; the application declares {declared}.",
    ),
    "FND_ID_GSTIN_MISMATCH": (
        "GSTIN in documents differs from declared GSTIN",
        "A document shows GSTIN {observed}; the application declares {declared}.",
    ),
    "FND_ID_NAME_MISMATCH": (
        "Account holder name differs from the applicant",
        "Bank statement account holder '{observed}' does not match the business "
        "'{business_name}' or applicant '{applicant_name}' (similarity {similarity}).",
    ),
    "FND_DOC_MISSING_REQUIRED": (
        "Required document not provided",
        "No {doc_type} was found in the submission; the policy requires it.",
    ),
    "FND_DOC_UNKNOWN_PAGES": (
        "Pages of unknown type",
        "{count} of {total} page(s) could not be identified as a known document type.",
    ),
    "FND_DOC_IMAGE_ONLY_PAGES": (
        "Pages could not be read",
        "{count} page(s) have no readable text and were not analysed.",
    ),
    "FND_DOC_VISION_TRANSCRIBED": (
        "Pages read via vision transcription",
        "{count} page(s) were transcribed verbatim by vision AI from images/scans; "
        "verify critical values.",
    ),
    "FND_DOC_VISION_LOW_LEGIBILITY": (
        "Low legibility on vision-transcribed pages",
        "{count} vision-transcribed page(s) had low legibility confidence or illegible cells.",
    ),
    "FND_DOC_TYPE_MISMATCH": (
        "Document content differs from its label",
        "A file labelled {declared} contains a {observed} ({mismatch}).",
    ),
    "FND_DOC_DUPLICATE_FILE": (
        "Same file uploaded more than once",
        "A file was uploaded more than once in this submission; the copy was skipped.",
    ),
    "FND_DOC_FILE_INVALID": (
        "File could not be processed",
        "A file failed validation ({failure_code}) and was skipped.",
    ),
    "FND_DOC_EXTRACTION_PARTIAL": (
        "Document only partly verified",
        "Values were extracted from the {doc_type} on pages {pages}, but only partly verified "
        "({detail}).",
    ),
    "FND_DOC_EXTRACTION_FAILED": (
        "Document could not be extracted reliably",
        "Extraction of the {doc_type} on pages {pages} did not pass its checks ({detail}); its "
        "values are not used.",
    ),
    "FND_DOC_BALANCE_CHECK_FAILURES": (
        "Running balances do not reconcile on some rows",
        "{observed_pct}% of statement rows pass the running-balance check, below the "
        "{limit_pct}% minimum.",
    ),
    "FND_DOC_HIGH_UNCLASSIFIED": (
        "Many credits could not be classified",
        "Unclassified credits are {observed_pct}% of all credits, above the {limit_pct}% limit; "
        "they are not counted as revenue.",
    ),
}


def inr(value: Decimal) -> str:
    """₹ with Indian grouping and 2 decimals: 500000 → ₹5,00,000.00; negatives keep the sign."""
    q = value.quantize(Decimal("0.01"))
    sign = "-" if q < 0 else ""
    whole, frac = f"{abs(q):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups) + "," + tail
    return f"{sign}₹{whole}.{frac}"


def pct(value: Decimal, places: str = "0.1") -> str:
    """Ratio → percentage string, e.g. 0.3125 → '31.3'."""
    return str((value * 100).quantize(Decimal(places)))
