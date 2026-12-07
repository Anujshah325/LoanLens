"""
app/services/document_pipeline.py
---------------------------------
The document pipeline run by ingestion (M04 §4.2 steps 6–7): read page text, split/verify into
documents (M05), run each document's extractor (M06), and persist pages, documents and the
extracted rows.

Writes go into the caller's session and are NOT committed here: the ingestion service commits
them together with the PROCESSED status, so a superseded run leaves nothing behind.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import PolicyProfileNotFoundError
from app.domain.enums import DocumentType, ExtractionStatus, TextMethod
from app.extractors import EXTRACTORS, ExtractionInput
from app.extractors.bank_statement import BankRow, ExtractionResult, dedupe_statements
from app.extractors.common import ExtractionIssue
from app.prompts.vision import PROMPT_VERSION as VISION_PROMPT_VERSION
from app.repositories.applications_repo import get_application_by_id
from app.repositories.documents_repo import (
    delete_stale_split_rows,
    load_vision_cache,
    upsert_documents,
    upsert_submission_pages,
)
from app.repositories.transactions_repo import replace_document_transactions
from app.services.ingestion_service import PipelineResult
from app.services.policy_service import get_active_profile
from app.splitter import LocalSubmissionFile, read_pages, split_and_verify
from app.splitter.grouping import document_id_for
from app.splitter.types import PageText, SplitResult
from app.splitter.vision import (
    CachedTranscription,
    InMemoryTranscriptionCache,
    vision_only_signals,
)

logger = logging.getLogger(__name__)

PAGE_ID_NAMESPACE = uuid.UUID("0b6f7d1e-2f61-4f0e-8d0c-7a3f5e1c9b24")
TXN_ID_NAMESPACE = uuid.UUID("9d4e8b2a-61c7-4f3b-a0e5-2c8f7d1b6e93")
_NOT_EXTRACTABLE = frozenset({DocumentType.UNKNOWN, DocumentType.OTHER})


def _default_llm() -> Any | None:
    try:
        from app.services.llm import get_llm

        return get_llm("splitter")
    except Exception:
        # A misconfigured LLM must not stop ingestion: unclear pages stay UNKNOWN (R-12).
        logger.exception("Splitter LLM unavailable; unclear pages will stay UNKNOWN.")
        return None


def _default_vision_llm() -> Any | None:
    try:
        from app.services.llm import get_vision_llm

        return get_vision_llm()
    except Exception:
        logger.exception("Vision LLM unavailable; image pages will stay NONE.")
        return None


@dataclass(frozen=True)
class _ProfileInputs:
    required_documents: list[DocumentType]
    balance_ok_min: Decimal
    balance_ok_partial_min: Decimal


_DEFAULT_OK_MIN, _DEFAULT_PARTIAL_MIN = Decimal("0.98"), Decimal("0.90")  # M06 §3.1 step 8


async def _profile_inputs(db: AsyncSession, application_id: uuid.UUID) -> _ProfileInputs:
    """Required documents (M05 completeness) and extraction thresholds (M06) from the active
    profile of the application's key."""
    app_row = await get_application_by_id(db, application_id)
    if app_row is not None:
        try:
            _, spec = await get_active_profile(db, app_row.policy_profile_key)
        except PolicyProfileNotFoundError:
            # M12 raises FND_SYS_POLICY_UNAVAILABLE at analysis time; ingestion can go on.
            logger.warning(
                "No active policy profile '%s'; completeness check skipped, default "
                "extraction thresholds used.",
                app_row.policy_profile_key,
            )
        else:
            return _ProfileInputs(
                [d.type for d in spec.required_documents],
                spec.extraction.balance_ok_min,
                spec.extraction.balance_ok_partial_min,
            )
    return _ProfileInputs([], _DEFAULT_OK_MIN, _DEFAULT_PARTIAL_MIN)


@dataclass
class _Extraction:
    status: ExtractionStatus
    summary: dict[str, Any]
    version: str | None = None
    rows: list[BankRow] = field(default_factory=list)


def _not_run(doc_type: DocumentType) -> _Extraction:
    if doc_type in _NOT_EXTRACTABLE:
        return _Extraction(ExtractionStatus.SKIPPED, {"reason": "not_extractable"})
    return _Extraction(ExtractionStatus.SKIPPED, {"reason": "no_extractor_yet"})


def run_extractors(
    result: SplitResult,
    files: list[LocalSubmissionFile],
    pages: list[PageText],
    profile: _ProfileInputs,
    llm: Any | None,
) -> dict[tuple[uuid.UUID, int], _Extraction]:
    """Run the registered extractor for each document (blocking; call in a thread). One
    document failing never fails the submission: it becomes FAILED with an issue (M04 §4.2)."""
    by_file = {f.file_id: f for f in files}
    texts = {p.page_number: p for p in pages}
    out: dict[tuple[uuid.UUID, int], _Extraction] = {}
    bank_results: list[tuple[tuple[uuid.UUID, int], ExtractionResult]] = []
    for doc in result.documents:
        extractor = EXTRACTORS.get(doc.doc_type)
        if extractor is None or doc.doc_type in _NOT_EXTRACTABLE:
            out[doc.key] = _not_run(doc.doc_type)
            continue
        f = by_file[doc.file_id]
        data = ExtractionInput(
            pdf_path=f.path,
            pages=[
                (n, n - f.first_page_number + 1) for n in range(doc.page_start, doc.page_end + 1)
            ],
            first_page_text=texts[doc.page_start].text,
            balance_ok_min=profile.balance_ok_min,
            balance_ok_partial_min=profile.balance_ok_partial_min,
            page_words={n: texts[n].words for n in range(doc.page_start, doc.page_end + 1)},
            page_texts={n: texts[n].text for n in range(doc.page_start, doc.page_end + 1)},
            vision_pages={
                n
                for n in range(doc.page_start, doc.page_end + 1)
                if texts[n].text_method == TextMethod.LLM_VISION
            },
        )
        try:
            extracted = extractor.extract(data, llm=llm)
        except Exception as exc:
            logger.exception("Extractor %s crashed on document %s", extractor.version, doc.key)
            issue = ExtractionIssue(
                code="EXTRACTION_ERROR",
                page_number=doc.page_start,
                message=f"Extractor failed: {type(exc).__name__}",
            )
            out[doc.key] = _Extraction(
                ExtractionStatus.FAILED,
                {"issues": [issue.model_dump(mode="json")]},
                extractor.version,
            )
            continue
        bank_results.append((doc.key, extracted))
        out[doc.key] = _Extraction(extracted.status, {}, extractor.version)

    # Several statements of the same account: drop overlapping rows, flag period gaps.
    dedupe_statements(bank_results)
    for key, extracted in bank_results:
        entry = out[key]
        entry.status = extracted.status  # de-duplication can change it (duplicate statement)
        entry.rows = extracted.rows
        entry.summary = {
            **extracted.summary,
            "issues": [i.model_dump(mode="json") for i in extracted.issues],
        }
    return out


def _txn_row(submission_id: uuid.UUID, document_id: uuid.UUID, row: BankRow) -> dict[str, Any]:
    return {
        "id": uuid.uuid5(TXN_ID_NAMESPACE, f"{document_id}:{row.row_index}"),
        "document_id": document_id,
        "submission_id": submission_id,
        "row_index": row.row_index,
        "page_number": row.page_number,
        "txn_date": row.txn_date,
        "value_date": row.value_date,
        "narration": row.narration,
        "reference": row.reference,
        "direction": str(row.direction),
        "amount": row.amount,
        "balance": row.balance,
        "balance_check_ok": row.balance_check_ok,
        "counterparty_key": row.counterparty_key[:200] if row.counterparty_key else None,
        "rule_tags": row.rule_tags,
    }


async def persist_split(
    db: AsyncSession,
    *,
    submission_id: uuid.UUID,
    pages: list[PageText],
    result: SplitResult,
    extractions: dict[tuple[uuid.UUID, int], _Extraction] | None = None,
) -> dict[str, str]:
    """Upsert documents, pages and transactions; returns extraction status per document id."""
    extractions = extractions or {}
    now = datetime.now(UTC)
    statuses: dict[str, str] = {}
    doc_rows: list[dict[str, Any]] = []
    for d in result.documents:
        doc_id = document_id_for(d.key)
        extraction = extractions.get(d.key) or _not_run(d.doc_type)
        status, summary = extraction.status, extraction.summary
        statuses[str(doc_id)] = str(status)
        doc_rows.append(
            {
                "id": doc_id,
                "submission_id": submission_id,
                "file_id": d.file_id,
                "doc_type": str(d.doc_type),
                "declared_doc_type": str(d.declared_doc_type) if d.declared_doc_type else None,
                "type_verified": d.type_verified,
                "page_start": d.page_start,
                "page_end": d.page_end,
                "text_method": str(d.text_method),
                "confidence": d.confidence,
                "extraction_status": str(status),
                "extraction_summary": {**summary, "mismatch": d.mismatch},
                "extractor_version": extraction.version,
                "created_at": now,
            }
        )
    texts = {p.page_number: p for p in pages}
    page_rows = [
        {
            "id": uuid.uuid5(PAGE_ID_NAMESPACE, f"{submission_id}:{c.page_number}"),
            "submission_id": submission_id,
            "page_number": c.page_number,
            "file_id": c.file_id,
            "page_in_file": c.page_in_file,
            "page_text": texts[c.page_number].text,
            "char_count": texts[c.page_number].char_count,
            "has_text_layer": texts[c.page_number].has_text_layer,
            "text_method": str(texts[c.page_number].text_method),
            "vision_confidence": texts[c.page_number].vision_confidence,
            "vision_prompt_version": texts[c.page_number].vision_prompt_version,
            "detected_type": str(c.detected_type),
            "confidence": c.confidence,
            "method": str(c.method),
            "signals": c.signals,
            "document_id": document_id_for(c.document_key) if c.document_key else None,
        }
        for c in result.pages
    ]
    # Documents first (pages reference them), then pages, then anything a previous run of this
    # same submission produced that this run did not.
    await upsert_documents(db, doc_rows)
    for start in range(0, len(page_rows), 200):  # keep statements well under bind-param limits
        await upsert_submission_pages(db, page_rows[start : start + 200])
    for d in result.documents:
        extraction = extractions.get(d.key)
        if extraction is not None and extraction.version is not None:
            doc_id = document_id_for(d.key)
            await replace_document_transactions(
                db, doc_id, [_txn_row(submission_id, doc_id, r) for r in extraction.rows]
            )
    await delete_stale_split_rows(
        db,
        submission_id,
        keep_document_ids={r["id"] for r in doc_rows},
        max_page_number=max((p.page_number for p in pages), default=0),
    )
    return statuses


class SplitterPipeline:
    """M05 + M06 behind the ingestion `DocumentPipeline` seam."""

    def __init__(
        self,
        llm_factory: Callable[[], Any | None] = _default_llm,
        vision_llm_factory: Callable[[], Any | None] = _default_vision_llm,
    ) -> None:
        self._llm_factory = llm_factory
        self._vision_llm_factory = vision_llm_factory

    async def run(
        self,
        db: AsyncSession,
        *,
        submission_id: uuid.UUID,
        application_id: uuid.UUID,
        files: list[LocalSubmissionFile],
    ) -> PipelineResult:
        profile = await _profile_inputs(db, application_id)
        cached_rows = await load_vision_cache(
            db,
            checksums=list({f.file_checksum for f in files if f.file_checksum}),
            prompt_version=VISION_PROMPT_VERSION,
        )
        cache = InMemoryTranscriptionCache(
            {
                (cs, page.page_in_file, VISION_PROMPT_VERSION): CachedTranscription(
                    page_text=page.page_text,
                    char_count=page.char_count,
                    has_text_layer=page.has_text_layer,
                    text_method=TextMethod(page.text_method),
                    vision_confidence=page.vision_confidence,
                    vision_prompt_version=page.vision_prompt_version,
                    # Only the transcription's own signals: the row also holds that run's
                    # classification (e.g. reason=duplicate_file), which is not reusable.
                    signals=vision_only_signals(page.signals),
                )
                for cs, page in cached_rows
            }
        )
        vision_llm = self._vision_llm_factory()
        pages = await asyncio.to_thread(read_pages, files, vision=vision_llm, cache=cache)
        llm = self._llm_factory()
        result = await asyncio.to_thread(
            split_and_verify,
            files,
            pages,
            llm=llm,
            required_documents=profile.required_documents,
        )
        extractions = await asyncio.to_thread(run_extractors, result, files, pages, profile, llm)
        statuses = await persist_split(
            db, submission_id=submission_id, pages=pages, result=result, extractions=extractions
        )
        duplicate_files = {d.file_id for d in result.manifest.duplicate_files}
        readable = sum(1 for p in pages if p.has_text_layer and p.file_id not in duplicate_files)
        logger.info(
            "Submission %s split into %d document(s); %d/%d page(s) readable",
            submission_id,
            len(result.documents),
            readable,
            len(pages),
            extra={"submission_id": str(submission_id)},
        )
        return PipelineResult(
            manifest=result.manifest.model_dump(mode="json"),
            extraction_status_by_document=statuses,
            readable_pages=readable,
        )
