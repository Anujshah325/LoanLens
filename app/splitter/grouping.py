"""
app/splitter/grouping.py
------------------------
Context smoothing and grouping of classified pages into documents (M05 §4.3 end, §4.4).
Grouping runs within ONE file: a document never spans two files.
"""

import re
import uuid
from collections.abc import Callable, Sequence
from decimal import Decimal

from app.domain.enums import ClassificationMethod, DocumentType, TextMethod
from app.splitter.types import DocumentDraft, PageClassification, PageText

CONTEXT_CONFIDENCE = Decimal("0.550")

# --- boundary keys: same type, but clearly a different document --------------------------------

_ACCOUNT_RE = re.compile(
    r"\b(?:a/c|account)\s*(?:no|number)\.?\s*[:\-]?\s*([0-9xX*][0-9xX*\s-]{3,30}[0-9])",
    re.IGNORECASE,
)
_PERIOD_RE = re.compile(
    r"(?:statement\s+period|period)\s*[:\-]?\s*(.{6,30}?)\s+(?:to|-)\s+(.{6,30}?)(?:\||$|\n)",
    re.IGNORECASE | re.MULTILINE,
)
_GST_PERIOD_RE = re.compile(r"return\s+period\s*[:\-]?\s*([A-Za-z0-9 ,/-]{3,30})", re.IGNORECASE)
_AY_RE = re.compile(r"assessment\s+year\s*[:\-]?\s*(20\d\d\s*-\s*\d{2,4})", re.IGNORECASE)
_FY_RE = re.compile(
    r"(?:as\s+at|year\s+ended|period\s+ended)\s+([0-9]{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+,?\s+20\d\d"
    r"|[0-9]{1,2}[/-][0-9]{1,2}[/-]20\d\d|[A-Za-z]+\s+[0-9]{1,2},?\s+20\d\d)",
    re.IGNORECASE,
)


def _norm(value: str) -> str:
    return " ".join(value.split()).lower()


def _bank_key(text: str) -> str | None:
    """Last 4 digits of the account number (compare works on masked numbers too), plus the
    statement period when printed."""
    m = _ACCOUNT_RE.search(text)
    if not m:
        return None
    digits = re.sub(r"\D", "", m.group(1))
    if len(digits) < 4:
        return None
    period = _PERIOD_RE.search(text)
    suffix = f"|{_norm(period.group(1))}-{_norm(period.group(2))}" if period else ""
    return digits[-4:] + suffix


def _first_group(rx: re.Pattern[str]) -> Callable[[str], str | None]:
    def key(text: str) -> str | None:
        m = rx.search(text)
        return re.sub(r"\s+", "", m.group(1)).lower() if m else None

    return key


BOUNDARY_KEYS: dict[DocumentType, Callable[[str], str | None]] = {
    DocumentType.BANK_STATEMENT: _bank_key,
    DocumentType.GST_RETURN: _first_group(_GST_PERIOD_RE),
    DocumentType.ITR: _first_group(_AY_RE),
    DocumentType.FINANCIAL_STATEMENT: _first_group(_FY_RE),
}


def boundary_key(doc_type: DocumentType, text: str) -> str | None:
    fn = BOUNDARY_KEYS.get(doc_type)
    return fn(text) if fn else None


# --- smoothing -----------------------------------------------------------------------------


def smooth_context(
    pages: Sequence[PageClassification], texts: dict[int, PageText]
) -> None:
    """An UNKNOWN page with a text layer sandwiched between two pages of the same type T (in the
    same file) becomes T with confidence 0.55 (reason "context"). Modifies `pages` in place;
    decisions use the types from before smoothing, so it never cascades."""
    original = [p.detected_type for p in pages]
    for i in range(1, len(pages) - 1):
        prev_t, cur, next_t = original[i - 1], pages[i], original[i + 1]
        if (
            original[i] == DocumentType.UNKNOWN
            and texts[cur.page_number].has_text_layer
            and prev_t == next_t
            and prev_t not in (DocumentType.UNKNOWN, DocumentType.OTHER)
            and pages[i - 1].file_id == cur.file_id == pages[i + 1].file_id
        ):
            cur.signals = {**cur.signals, "reason": "context", "before_context": cur.signals}
            cur.detected_type = prev_t
            cur.confidence = CONTEXT_CONFIDENCE
            cur.method = ClassificationMethod.RULE


# --- grouping ------------------------------------------------------------------------------


def document_text_method(methods: Sequence[TextMethod]) -> TextMethod:
    distinct = set(methods)
    if len(distinct) == 1:
        return next(iter(distinct))
    return TextMethod.MIXED


def build_runs(
    pages: Sequence[PageClassification],
    labels: Sequence[DocumentType],
    texts: dict[int, PageText],
) -> list[tuple[DocumentType, list[PageClassification]]]:
    """Split one file's pages into runs: new run when the label changes or when a boundary key
    (account/period/AY/FY) differs from the current run's last known key."""
    runs: list[tuple[DocumentType, list[PageClassification]]] = []
    current_key: str | None = None
    for page, label in zip(pages, labels, strict=True):
        key = boundary_key(label, texts[page.page_number].text)
        if runs and runs[-1][0] == label and not (key and current_key and key != current_key):
            runs[-1][1].append(page)
            current_key = key or current_key
            continue
        runs.append((label, [page]))
        current_key = key
    return runs


def _document_confidence(run: list[PageClassification]) -> Decimal:
    """Minimum confidence over the pages that have a type. Unreadable/unclear pages inside a
    document are reported separately (manifest), so they don't zero the document's confidence;
    a document made only of UNKNOWN pages has confidence 0."""
    typed = [p.confidence for p in run if p.detected_type != DocumentType.UNKNOWN]
    return min(typed) if typed else Decimal("0.000")


def make_document(
    doc_type: DocumentType,
    run: list[PageClassification],
    texts: dict[int, PageText],
    *,
    declared: DocumentType | None = None,
    type_verified: bool | None = None,
    mismatch: str | None = None,
) -> DocumentDraft:
    draft = DocumentDraft(
        file_id=run[0].file_id,
        doc_type=doc_type,
        page_start=run[0].page_number,
        page_end=run[-1].page_number,
        confidence=_document_confidence(run),
        text_method=document_text_method([texts[p.page_number].text_method for p in run]),
        declared_doc_type=declared,
        type_verified=type_verified,
        mismatch=mismatch,
    )
    for p in run:
        p.document_key = draft.key
    return draft


def group_unlabelled(
    pages: list[PageClassification], texts: dict[int, PageText]
) -> list[DocumentDraft]:
    """One unlabelled file → documents (UNKNOWN pages form their own UNKNOWN documents)."""
    labels = [p.detected_type for p in pages]
    return [make_document(t, run, texts) for t, run in build_runs(pages, labels, texts)]


DOCUMENT_ID_NAMESPACE = uuid.UUID("6f1c2a52-5d1e-4a37-9a5e-0c4b1d7e9f10")


def document_id_for(key: tuple[uuid.UUID, int]) -> uuid.UUID:
    """Deterministic document id from (file_id, page_start): a re-run produces the same ids.
    File rows are per submission, so this is unique per submission."""
    return uuid.uuid5(DOCUMENT_ID_NAMESPACE, f"{key[0]}:{key[1]}")
