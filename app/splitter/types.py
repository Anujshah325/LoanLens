"""
app/splitter/types.py
---------------------
Data passed between the page reader, classifier, grouping/verification and the manifest
(M05 §4.6). Plain frozen dataclasses: no I/O, no ORM.
"""

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.domain.enums import ClassificationMethod, DocumentType, TextMethod


@dataclass(frozen=True)
class LocalSubmissionFile:
    """A VALID file downloaded to the worker (M05 §4.6). `path` is valid only during ingestion."""

    file_id: uuid.UUID
    file_index: int
    path: Path
    content_type: str
    declared_doc_type: str | None
    file_checksum: str
    first_page_number: int
    page_count: int


@dataclass(frozen=True)
class PageText:
    """Text of one page. `page_number` is 1-based across the whole submission."""

    page_number: int
    file_id: uuid.UUID
    page_in_file: int
    text: str
    char_count: int
    has_text_layer: bool
    text_method: TextMethod
    # Word boxes {text, x0, x1, top, bottom} kept from the same parse, so extractors (M06) don't
    # parse the page a second time. Not persisted.
    words: tuple[dict[str, Any], ...] = field(default=(), compare=False, repr=False)
    vision_confidence: Decimal | None = None
    vision_prompt_version: str | None = None
    vision_signals: dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass
class PageClassification:
    """Final type of one page plus how it was decided (persisted to `submission_pages`)."""

    page_number: int
    file_id: uuid.UUID
    page_in_file: int
    detected_type: DocumentType
    confidence: Decimal
    method: ClassificationMethod
    signals: dict[str, Any] = field(default_factory=dict)
    document_key: tuple[uuid.UUID, int] | None = None  # (file_id, page_start) of its document


# Why a document's type differs from the uploader's label (M05 §4.4a → M09 FND_DOC_TYPE_MISMATCH).
MISMATCH_WHOLE_FILE = "WHOLE_FILE"  # the whole labelled file is another type (HIGH)
MISMATCH_EXTRA_DOCUMENT = "EXTRA_DOCUMENT"  # labelled file also contains another document (MEDIUM)


@dataclass
class DocumentDraft:
    """One document = a contiguous page range inside ONE file."""

    file_id: uuid.UUID
    doc_type: DocumentType
    page_start: int
    page_end: int
    confidence: Decimal
    text_method: TextMethod
    declared_doc_type: DocumentType | None = None
    type_verified: bool | None = None  # None for unlabelled files
    mismatch: str | None = None

    @property
    def key(self) -> tuple[uuid.UUID, int]:
        return (self.file_id, self.page_start)


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: uuid.UUID
    file_id: uuid.UUID
    doc_type: DocumentType
    page_start: int
    page_end: int
    confidence: Decimal
    declared_doc_type: DocumentType | None = None
    type_verified: bool | None = None
    mismatch: str | None = None


class DuplicateFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: uuid.UUID
    duplicate_of_file_id: uuid.UUID


class Manifest(BaseModel):
    """What the submission contains (M05 §4.5). Stored in the SUBMISSION_PROCESSED audit event."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entries: list[ManifestEntry]
    missing_required_documents: list[DocumentType]
    unknown_page_numbers: list[int]
    image_only_page_numbers: list[int]
    duplicate_files: list[DuplicateFile]


@dataclass
class SplitResult:
    pages: list[PageClassification]
    documents: list[DocumentDraft]
    manifest: Manifest
