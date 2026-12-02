"""
app/splitter
------------
M05 document splitter & page reader. Public interface (M05 §4.6):

    read_pages(files) -> list[PageText]
    split_and_verify(files, pages, *, llm, required_documents) -> SplitResult

Pure apart from reading local files and the optional LLM client; persistence is done by the
ingestion pipeline (M04).
"""

from app.splitter.page_text import read_pages
from app.splitter.split import split_and_verify
from app.splitter.types import (
    DocumentDraft,
    LocalSubmissionFile,
    Manifest,
    ManifestEntry,
    PageClassification,
    PageText,
    SplitResult,
)

__all__ = [
    "DocumentDraft",
    "LocalSubmissionFile",
    "Manifest",
    "ManifestEntry",
    "PageClassification",
    "PageText",
    "SplitResult",
    "read_pages",
    "split_and_verify",
]
