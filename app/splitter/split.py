"""
app/splitter/split.py
---------------------
`split_and_verify` (M05 §4.6): classify every page (rules → LLM fallback → context smoothing),
group unlabelled files, verify labelled ones, skip duplicate files, and build the manifest with
the completeness check. Pure apart from the optional LLM client.
"""

import logging
from decimal import Decimal
from typing import Any

from app.domain.enums import ClassificationMethod, DocumentType
from app.splitter.grouping import document_id_for, group_unlabelled, smooth_context
from app.splitter.llm_fallback import classify_unclear_pages
from app.splitter.rules import classify_text
from app.splitter.types import (
    DocumentDraft,
    DuplicateFile,
    LocalSubmissionFile,
    Manifest,
    ManifestEntry,
    PageClassification,
    PageText,
    SplitResult,
)
from app.splitter.verify import verify_labelled

logger = logging.getLogger(__name__)

_ZERO = Decimal("0.000")
_NOT_PRESENT = frozenset({DocumentType.UNKNOWN, DocumentType.OTHER})


def _classify(
    pages: list[PageText], skip: set[int], llm: Any | None
) -> dict[int, PageClassification]:
    """Rules first; unclear text pages go to the LLM in batches."""
    out: dict[int, PageClassification] = {}
    unclear: list[PageText] = []
    unclear_scores: dict[int, dict[str, int]] = {}
    for page in pages:
        if page.page_number in skip:
            continue
        if not page.has_text_layer:
            sig = {"reason": "image_only", **page.vision_signals}
            out[page.page_number] = PageClassification(
                page.page_number,
                page.file_id,
                page.page_in_file,
                DocumentType.UNKNOWN,
                _ZERO,
                ClassificationMethod.NONE,
                sig,
            )
            continue
        rule = classify_text(page.text)
        if rule.doc_type is not None:
            # Vision signals first: this classification's own keys always win.
            sig = {
                **page.vision_signals,
                "reason": "rules",
                "matched": list(rule.matched),
                "scores": rule.scores,
            }
            out[page.page_number] = PageClassification(
                page.page_number,
                page.file_id,
                page.page_in_file,
                rule.doc_type,
                rule.confidence,
                ClassificationMethod.RULE,
                sig,
            )
        else:
            unclear.append(page)
            unclear_scores[page.page_number] = rule.scores

    verdicts = classify_unclear_pages(unclear, llm)
    for page in unclear:
        v = verdicts[page.page_number]
        accepted = v.reason == "llm"
        signals: dict[str, Any] = {
            **page.vision_signals,
            "reason": v.reason,
            "scores": unclear_scores[page.page_number],
        }
        if v.detail:
            signals["llm_reason"] = v.detail
        if not accepted and v.confidence:
            signals["llm_confidence"] = str(v.confidence)
        out[page.page_number] = PageClassification(
            page.page_number,
            page.file_id,
            page.page_in_file,
            v.doc_type,
            v.confidence if accepted else _ZERO,
            ClassificationMethod.LLM if accepted else ClassificationMethod.NONE,
            signals,
        )
    return out


def find_duplicate_files(files: list[LocalSubmissionFile]) -> dict[Any, Any]:
    """file_id → file_id of the first file (by file_index) with the same checksum."""
    first_by_checksum: dict[str, Any] = {}
    duplicates: dict[Any, Any] = {}
    for f in sorted(files, key=lambda x: x.file_index):
        if f.file_checksum in first_by_checksum:
            duplicates[f.file_id] = first_by_checksum[f.file_checksum]
        else:
            first_by_checksum[f.file_checksum] = f.file_id
    return duplicates


def split_and_verify(
    files: list[LocalSubmissionFile],
    pages: list[PageText],
    *,
    llm: Any | None,
    required_documents: list[DocumentType],
) -> SplitResult:
    """Every page ends up in exactly one document, or is UNKNOWN without a document (only the
    pages of a duplicate file, which are skipped)."""
    texts = {p.page_number: p for p in pages}
    duplicates = find_duplicate_files(files)
    duplicate_pages = {p.page_number for p in pages if p.file_id in duplicates}
    classified = _classify(pages, duplicate_pages, llm)

    documents: list[DocumentDraft] = []
    for f in sorted(files, key=lambda x: x.file_index):
        if f.file_id in duplicates:
            continue
        file_pages = [classified[p.page_number] for p in pages if p.file_id == f.file_id]
        if not file_pages:
            continue
        smooth_context(file_pages, texts)
        if f.declared_doc_type:
            documents.extend(verify_labelled(file_pages, DocumentType(f.declared_doc_type), texts))
        else:
            documents.extend(group_unlabelled(file_pages, texts))

    all_pages: list[PageClassification] = []
    for p in pages:
        if p.page_number in duplicate_pages:
            all_pages.append(
                PageClassification(
                    p.page_number,
                    p.file_id,
                    p.page_in_file,
                    DocumentType.UNKNOWN,
                    _ZERO,
                    ClassificationMethod.NONE,
                    {
                        "reason": "duplicate_file",
                        "duplicate_of_file_id": str(duplicates[p.file_id]),
                    },
                )
            )
        else:
            all_pages.append(classified[p.page_number])

    return SplitResult(
        pages=all_pages,
        documents=documents,
        manifest=build_manifest(documents, all_pages, texts, duplicates, required_documents),
    )


def build_manifest(
    documents: list[DocumentDraft],
    pages: list[PageClassification],
    texts: dict[int, PageText],
    duplicates: dict[Any, Any],
    required_documents: list[DocumentType],
) -> Manifest:
    present = {d.doc_type for d in documents} - _NOT_PRESENT
    unknown_pages = sorted(
        p
        for d in documents
        if d.doc_type == DocumentType.UNKNOWN
        for p in range(d.page_start, d.page_end + 1)
    )
    duplicate_page_numbers = {p.page_number for p in pages if p.document_key is None}
    return Manifest(
        entries=[
            ManifestEntry(
                document_id=document_id_for(d.key),
                file_id=d.file_id,
                doc_type=d.doc_type,
                page_start=d.page_start,
                page_end=d.page_end,
                confidence=d.confidence,
                declared_doc_type=d.declared_doc_type,
                type_verified=d.type_verified,
                mismatch=d.mismatch,
            )
            for d in documents
        ],
        missing_required_documents=[t for t in required_documents if t not in present],
        unknown_page_numbers=unknown_pages,
        image_only_page_numbers=sorted(
            n for n, t in texts.items() if not t.has_text_layer and n not in duplicate_page_numbers
        ),
        duplicate_files=[
            DuplicateFile(file_id=fid, duplicate_of_file_id=orig)
            for fid, orig in duplicates.items()
        ],
    )
