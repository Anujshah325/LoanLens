"""
app/extractors/common.py
------------------------
Deterministic parsing helpers shared by all extractors (M06 §2). Never guess: anything that
cannot be parsed returns None and the caller records an issue.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict

PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
GSTIN_RE = re.compile(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
IFSC_RE = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")
UDYAM_RE = re.compile(r"\bUDYAM-[A-Z]{2}-[0-9]{2}-[0-9]{7}\b", re.IGNORECASE)


class ExtractionIssue(BaseModel):
    """A problem found while extracting; becomes a finding in M09."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    page_number: int | None = None
    message: str


def normalise_text(value: str) -> str:
    """Collapse all whitespace (incl. newlines inside table cells) to single spaces."""
    return " ".join(value.split())


# --- amounts -------------------------------------------------------------------------------

_CURRENCY_RE = re.compile(r"^(?:₹|rs\.?|inr)\s*", re.IGNORECASE)
_MARKER_RE = re.compile(r"\s*(cr|dr)\.?$", re.IGNORECASE)  # "1,234.00 Cr" and "1,234.00Cr"
_NUMBER_RE = re.compile(r"^\d{1,3}(?:,\d{2,3})*(?:\.\d+)?$|^\d+(?:\.\d+)?$")
_BLANKS = frozenset({"", "-", "--", "—", "–", "nil", "n/a", "na"})
_RUPEE_SUFFIX_RE = re.compile(r"\s*/-$")  # "1,234/-" (Indian "and no paise")
# DB columns are NUMERIC(18,2): at most 16 integer digits and 2 decimals. Anything larger is
# OCR noise (e.g. a reference number in the amount column) and would abort the whole insert.
MAX_INTEGER_DIGITS = 16
MAX_DECIMAL_PLACES = 2


@dataclass(frozen=True)
class ParsedAmount:
    """`value` is signed: brackets, a leading minus or a `Dr` marker make it negative.
    `marker` keeps the printed Cr/Dr (for amount + Dr/Cr layouts and Dr balances)."""

    value: Decimal
    marker: str | None  # "CR" | "DR" | None


def parse_amount_detail(text: str | None) -> ParsedAmount | None:
    if text is None:
        return None
    s = normalise_text(text)
    if s.lower() in _BLANKS:
        return None
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1].strip()
    s = _RUPEE_SUFFIX_RE.sub("", s)
    marker = None
    m = _MARKER_RE.search(s)
    if m:
        marker = m.group(1).upper()
        s = s[: m.start()].strip()
    for _ in range(2):  # sign before or after the currency: "-₹ 1,234", "INR -1,234.00"
        if s.startswith("-"):
            negative, s = True, s[1:].strip()
        elif s.startswith("+"):
            s = s[1:].strip()
        s = _CURRENCY_RE.sub("", s).strip()
    if not _NUMBER_RE.match(s):
        return None
    whole, _, frac = s.replace(",", "").partition(".")
    if len(whole.lstrip("0")) > MAX_INTEGER_DIGITS or len(frac) > MAX_DECIMAL_PLACES:
        return None
    try:
        value = Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None
    if negative or marker == "DR":
        value = -value
    return ParsedAmount(value, marker)


def parse_amount(text: str | None) -> Decimal | None:
    """`1,23,456.78`, `₹ 1,234`, `Rs. 1,234.00`, `INR 1234`, `1,234.00 Cr` (+), `1,234.00 Dr` (−),
    `(1,234.00)` (−), `-1,234.00` (−); blanks / `-` / `—` → None. Exact digits, no floats."""
    parsed = parse_amount_detail(text)
    return parsed.value if parsed else None


# --- dates ---------------------------------------------------------------------------------

_DATE_FORMATS = (
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d.%m.%y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d %b %Y",
    "%d %b %y",
    "%d/%b/%Y",
    "%d %B %Y",
    "%d-%B-%Y",
    "%Y-%m-%d",  # ISO is unambiguous
)


# Plausibility bounds: an OCR misread such as "01/01/0001" must not become a real date (it
# would stretch the statement window over centuries).
MIN_PLAUSIBLE_YEAR = 1950
MAX_PLAUSIBLE_YEAR = 2100
_TIME_SUFFIX_RE = re.compile(r"\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?$", re.IGNORECASE)
_SEPT_RE = re.compile(r"\bsept\b", re.IGNORECASE)


def parse_date(text: str | None) -> date | None:
    """Day-first date parsing over common Indian statement formats (a trailing time such as
    `10:30` or `10:30:00 AM` is ignored; `Sept` reads as `Sep`). None if not a plausible date."""
    if not text:
        return None
    s = normalise_text(text).strip(" ,")
    s = _SEPT_RE.sub("Sep", _TIME_SUFFIX_RE.sub("", s))
    if not s or len(s) > 20:
        return None
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(s, fmt).date()
        except ValueError:
            continue
        return parsed if MIN_PLAUSIBLE_YEAR <= parsed.year <= MAX_PLAUSIBLE_YEAR else None
    return None


def mask_account(raw: str | None) -> str | None:
    """`900083449536` → `XXXX9536` (keeps only the last 4 digits)."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    return f"XXXX{digits[-4:]}" if len(digits) >= 4 else None
