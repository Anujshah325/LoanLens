"""
app/splitter/verify.py
----------------------
Verification of labelled files (M05 §4.4a, D-031). The uploader's label is trusted only as far
as the content agrees with it:

- a page agrees with label D if it was detected as D, is UNKNOWN/unclear, or its detected type
  has confidence < 0.80 (continuation pages are often unclear);
- no page confidently another type → one document of type D, `type_verified=true`;
- every confidently-typed page is another type → the whole file is that type,
  `type_verified=false`, mismatch WHOLE_FILE (HIGH in M09);
- otherwise → split: the D parts stay verified, the other parts become their own documents with
  `type_verified=false`, mismatch EXTRA_DOCUMENT (MEDIUM in M09).
"""

from decimal import Decimal

from app.domain.enums import ClassificationMethod, DocumentType
from app.splitter.grouping import build_runs, make_document
from app.splitter.types import (
    MISMATCH_EXTRA_DOCUMENT,
    MISMATCH_WHOLE_FILE,
    DocumentDraft,
    PageClassification,
    PageText,
)

CONFIDENT = Decimal("0.80")
# Confidence of a page whose type comes from the uploader's label (content did not contradict it).
DECLARED_CONFIDENCE = Decimal("0.800")


def _is_confident(p: PageClassification) -> bool:
    return p.detected_type != DocumentType.UNKNOWN and p.confidence >= CONFIDENT


def _apply_declared(
    pages: list[PageClassification], declared: DocumentType, texts: dict[int, PageText]
) -> None:
    """Pages that merely agree (unclear / weak other type) are recorded as DECLARED. Pages with
    no text layer stay UNKNOWN: nobody could read them, so the label proves nothing."""
    for p in pages:
        if p.detected_type == declared and p.method != ClassificationMethod.NONE:
            continue
        if not texts[p.page_number].has_text_layer:
            continue
        p.signals = {
            "reason": "declared_label",
            "detected_type": str(p.detected_type),
            "detected_confidence": str(p.confidence),
            "detected": p.signals,
        }
        p.detected_type = declared
        p.confidence = DECLARED_CONFIDENCE
        p.method = ClassificationMethod.DECLARED


def verify_labelled(
    pages: list[PageClassification], declared: DocumentType, texts: dict[int, PageText]
) -> list[DocumentDraft]:
    """One labelled file → documents."""
    confident_other = [p for p in pages if _is_confident(p) and p.detected_type != declared]
    confident_declared = [p for p in pages if _is_confident(p) and p.detected_type == declared]

    if not confident_other:
        _apply_declared(pages, declared, texts)
        return [make_document(declared, pages, texts, declared=declared, type_verified=True)]

    if not confident_declared:
        other_types = {p.detected_type for p in confident_other}
        if len(other_types) == 1:
            actual = next(iter(other_types))
            return [
                make_document(
                    actual,
                    pages,
                    texts,
                    declared=declared,
                    type_verified=False,
                    mismatch=MISMATCH_WHOLE_FILE,
                )
            ]
        # Several other types and none of the label: group by content; nothing is verified.
        labels: list[DocumentType] = []
        last: DocumentType | None = None
        for p in pages:
            if _is_confident(p):
                last = p.detected_type
            labels.append(last)  # type: ignore[arg-type]  # fixed below for leading pages
        first = next(t for t in labels if t is not None)
        labels = [t if t is not None else first for t in labels]
        return [
            make_document(
                t, run, texts, declared=declared, type_verified=False, mismatch=MISMATCH_WHOLE_FILE
            )
            for t, run in build_runs(pages, labels, texts)
        ]

    # Mixed: split at the confidently-other runs.
    labels = [
        p.detected_type if (_is_confident(p) and p.detected_type != declared) else declared
        for p in pages
    ]
    documents: list[DocumentDraft] = []
    for doc_type, run in build_runs(pages, labels, texts):
        if doc_type == declared:
            _apply_declared(run, declared, texts)
            documents.append(
                make_document(doc_type, run, texts, declared=declared, type_verified=True)
            )
        else:
            documents.append(
                make_document(
                    doc_type,
                    run,
                    texts,
                    declared=declared,
                    type_verified=False,
                    mismatch=MISMATCH_EXTRA_DOCUMENT,
                )
            )
    return documents
