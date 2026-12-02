"""
app/splitter/page_text.py
-------------------------
Read the text of every page of a submission's VALID files (M05 §4.1). Pages are numbered across
the whole submission in file_index order, starting from each file's `first_page_number`.

PDF pages with a text layer → PDF_TEXT. Pages without one (scans) and image files need LLM
vision, which arrives in P1-15; until then they are returned empty with text_method NONE, so
M09 can raise FND_DOC_IMAGE_ONLY_PAGES and the human sees them.
"""

import logging

import pdfplumber

from app.domain.enums import TextMethod
from app.splitter.types import LocalSubmissionFile, PageText

logger = logging.getLogger(__name__)

MIN_TEXT_CHARS = 20  # M05 §4.1: below this a page is treated as having no text layer
_WORD_KEYS = ("text", "x0", "x1", "top", "bottom")


def _pdf_pages(f: LocalSubmissionFile) -> list[PageText]:
    pages: list[PageText] = []
    with pdfplumber.open(str(f.path)) as pdf:
        for index, page in enumerate(pdf.pages, start=1):
            try:
                text = page.extract_text(layout=True) or ""
                char_objects = len(page.chars)
                words = tuple(
                    {k: w[k] for k in _WORD_KEYS}
                    for w in page.extract_words(keep_blank_chars=False, use_text_flow=False)
                )
            except Exception:  # one damaged page must not lose the rest of the file
                logger.warning("Could not read text of page %d of file %s", index, f.file_id)
                text, char_objects, words = "", 0, ()
            char_count = len(text.strip())
            has_text = char_count >= MIN_TEXT_CHARS or char_objects >= MIN_TEXT_CHARS
            pages.append(
                PageText(
                    page_number=f.first_page_number + index - 1,
                    file_id=f.file_id,
                    page_in_file=index,
                    text=text if has_text else "",
                    char_count=char_count if has_text else 0,
                    has_text_layer=has_text,
                    text_method=TextMethod.PDF_TEXT if has_text else TextMethod.NONE,
                    words=words if has_text else (),
                )
            )
    if len(pages) != f.page_count:
        # M04 counted pages with the same library; a mismatch means the file changed on disk.
        raise ValueError(
            f"File {f.file_id} has {len(pages)} pages but ingestion recorded {f.page_count}."
        )
    return pages


def _unreadable_pages(f: LocalSubmissionFile) -> list[PageText]:
    return [
        PageText(
            page_number=f.first_page_number + i,
            file_id=f.file_id,
            page_in_file=i + 1,
            text="",
            char_count=0,
            has_text_layer=False,
            text_method=TextMethod.NONE,
        )
        for i in range(f.page_count)
    ]


def read_pages(files: list[LocalSubmissionFile]) -> list[PageText]:
    """Text of every page, in submission page order. (`vision`/`cache` parameters arrive with
    P1-15; image files are returned as unreadable pages until then.)"""
    pages: list[PageText] = []
    for f in sorted(files, key=lambda x: x.file_index):
        if f.content_type == "application/pdf":
            pages.extend(_pdf_pages(f))
        else:
            pages.extend(_unreadable_pages(f))
    return pages
