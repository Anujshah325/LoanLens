"""
app/extractors
--------------
M06 extractor registry. Each extractor turns one document's pages into typed rows with
deterministic code (R-09). Types without an extractor are marked SKIPPED (M06 §2).

Phase 1: bank statements (P1-07). GST/ITR arrive in Phase 2; the rest in Phase 3.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from app.domain.enums import DocumentType
from app.extractors.bank_statement import VERSION as BANK_VERSION
from app.extractors.bank_statement import ExtractionResult, extract_bank_statement


@dataclass(frozen=True)
class ExtractionInput:
    """One document handed to an extractor. `pdf_path` is valid only during ingestion."""

    pdf_path: Path
    pages: list[tuple[int, int]]  # (submission page_number, 1-based page_in_file)
    first_page_text: str
    balance_ok_min: Decimal
    balance_ok_partial_min: Decimal
    page_words: dict[int, Any] = field(default_factory=dict)  # from the page reader
    page_texts: dict[int, str] = field(default_factory=dict)  # for LLM_VISION pipe tables
    vision_pages: set[int] = field(default_factory=set)


class Extractor(Protocol):
    doc_type: DocumentType
    version: str  # stored in documents.extractor_version

    def extract(self, data: ExtractionInput, *, llm: Any | None) -> ExtractionResult: ...


class BankStatementExtractor:
    doc_type = DocumentType.BANK_STATEMENT
    version = BANK_VERSION

    def extract(self, data: ExtractionInput, *, llm: Any | None) -> ExtractionResult:
        return extract_bank_statement(
            data.pdf_path,
            data.pages,
            data.first_page_text,
            llm=llm,
            balance_ok_min=data.balance_ok_min,
            balance_ok_partial_min=data.balance_ok_partial_min,
            page_words=data.page_words,
            page_texts=data.page_texts,
            vision_pages=data.vision_pages,
        )


EXTRACTORS: dict[DocumentType, Extractor] = {
    DocumentType.BANK_STATEMENT: BankStatementExtractor(),
}
