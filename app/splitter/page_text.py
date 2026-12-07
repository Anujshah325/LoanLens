"""
app/splitter/page_text.py
-------------------------
Read the text of every page of a submission's VALID files (M05 §4.1). Pages are numbered across
the whole submission in file_index order, starting from each file's `first_page_number`.

PDF pages with a text layer -> PDF_TEXT.
Image files (JPEG/PNG) and PDF pages without a text layer -> LLM vision transcription (`vision.py`)
when enabled, cached by `(file_checksum, page_in_file, prompt_version)`. When vision is unavailable
or fails, pages stay empty with `text_method=NONE` so M09 raises `FND_DOC_IMAGE_ONLY_PAGES`.

Pages are read (and rasterised) sequentially because a pdfplumber document is not thread-safe;
the vision calls themselves run concurrently (`VISION_MAX_CONCURRENCY`), with at most
`2 x concurrency` rendered pages waiting at a time, and results keep submission page order.
"""

import contextvars
import logging
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any

import pdfplumber

from app.core.config import settings
from app.domain.enums import TextMethod
from app.prompts.vision import PROMPT_VERSION as VISION_PROMPT_VERSION
from app.splitter.types import LocalSubmissionFile, PageText
from app.splitter.vision import (
    CachedTranscription,
    TranscriptionCache,
    image_file_to_png_bytes,
    render_pdf_page_to_png_bytes,
    transcribe_image_page,
)

logger = logging.getLogger(__name__)

MIN_TEXT_CHARS = 20  # M05 §4.1: below this a page is treated as having no text layer
_WORD_KEYS = ("text", "x0", "x1", "top", "bottom")
_IMAGE_TYPES = frozenset({"image/jpeg", "image/png"})


def _from_vision_outcome(
    f: LocalSubmissionFile, page_in_file: int, outcome: CachedTranscription
) -> PageText:
    return PageText(
        page_number=f.first_page_number + page_in_file - 1,
        file_id=f.file_id,
        page_in_file=page_in_file,
        text=outcome.page_text,
        char_count=outcome.char_count,
        has_text_layer=outcome.has_text_layer,
        text_method=outcome.text_method,
        vision_confidence=outcome.vision_confidence,
        vision_prompt_version=outcome.vision_prompt_version,
        vision_signals=dict(outcome.signals),
    )


_UNREADABLE = CachedTranscription(
    page_text="",
    char_count=0,
    has_text_layer=False,
    text_method=TextMethod.NONE,
    signals={"reason": "unreadable_image"},
)


@dataclass(frozen=True)
class _PendingVision:
    """Placeholder for a page whose transcription is still running."""

    file: LocalSubmissionFile
    page_in_file: int
    future: Future


PageSlot = PageText | _PendingVision


class _VisionScheduler:
    """Runs vision transcriptions on a bounded thread pool. One call per (checksum, page): a
    file repeated in the same submission re-uses the first call's result."""

    def __init__(self, vision_llm: Any, cache: TranscriptionCache | None, max_workers: int):
        self._llm = vision_llm
        self._cache = cache
        self._max_pending = 2 * max_workers
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="vision")
        self._by_key: dict[tuple[str, int], Future] = {}
        self._running: set[Future] = set()

    def submit(
        self, f: LocalSubmissionFile, page_in_file: int, render: Callable[[], bytes]
    ) -> PageSlot:
        key = (f.file_checksum, page_in_file)
        if f.file_checksum and key in self._by_key:
            return _PendingVision(f, page_in_file, self._by_key[key])
        try:
            png_bytes = render()
        except Exception as exc:
            logger.warning(
                "Failed to rasterize page %d of %s: %s", page_in_file, f.file_id, type(exc).__name__
            )
            return _from_vision_outcome(f, page_in_file, _UNREADABLE)
        self._throttle()
        # Copy the caller's context into the worker thread (logging ids, LLM usage recorder).
        future = self._pool.submit(
            contextvars.copy_context().run,
            transcribe_image_page,
            png_bytes,
            vision_llm=self._llm,
            cache=self._cache,
            file_checksum=f.file_checksum,
            page_in_file=page_in_file,
        )
        self._running.add(future)
        if f.file_checksum:
            self._by_key[key] = future
        return _PendingVision(f, page_in_file, future)

    def _throttle(self) -> None:
        """Bound memory: never hold more than `2 x workers` rendered pages in flight."""
        self._running = {fut for fut in self._running if not fut.done()}
        while len(self._running) >= self._max_pending:
            done, _ = wait(self._running, return_when=FIRST_COMPLETED)
            self._running -= done

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)


def _resolve(slot: PageSlot) -> PageText:
    if isinstance(slot, PageText):
        return slot
    try:
        outcome = slot.future.result()
    except Exception as exc:  # transcribe_image_page never raises; defensive only
        logger.warning("Vision transcription crashed: %s", type(exc).__name__)
        outcome = _UNREADABLE
    return _from_vision_outcome(slot.file, slot.page_in_file, outcome)


def _cached(
    f: LocalSubmissionFile, page_in_file: int, cache: TranscriptionCache | None
) -> CachedTranscription | None:
    if cache is None or not f.file_checksum:
        return None
    return cache.get(f.file_checksum, page_in_file, VISION_PROMPT_VERSION)


def _pdf_pages(
    f: LocalSubmissionFile,
    *,
    vision: _VisionScheduler | None = None,
    cache: TranscriptionCache | None = None,
) -> list[PageSlot]:
    pages: list[PageSlot] = []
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
            if has_text:
                pages.append(
                    PageText(
                        page_number=f.first_page_number + index - 1,
                        file_id=f.file_id,
                        page_in_file=index,
                        text=text,
                        char_count=char_count,
                        has_text_layer=True,
                        text_method=TextMethod.PDF_TEXT,
                        words=words,
                    )
                )
                continue

            cached = _cached(f, index, cache)
            if cached is not None:
                pages.append(_from_vision_outcome(f, index, cached))
            elif vision is not None:
                pages.append(
                    vision.submit(f, index, lambda page=page: render_pdf_page_to_png_bytes(page))
                )
            else:
                pages.append(
                    PageText(
                        page_number=f.first_page_number + index - 1,
                        file_id=f.file_id,
                        page_in_file=index,
                        text="",
                        char_count=0,
                        has_text_layer=False,
                        text_method=TextMethod.NONE,
                    )
                )
    if len(pages) != f.page_count:
        raise ValueError(
            f"File {f.file_id} has {len(pages)} pages but ingestion recorded {f.page_count}."
        )
    return pages


def _image_page(
    f: LocalSubmissionFile,
    *,
    vision: _VisionScheduler | None = None,
    cache: TranscriptionCache | None = None,
) -> list[PageSlot]:
    cached = _cached(f, 1, cache)
    if cached is not None:
        return [_from_vision_outcome(f, 1, cached)]
    if vision is not None:
        return [vision.submit(f, 1, lambda: image_file_to_png_bytes(f.path))]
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


def read_pages(
    files: list[LocalSubmissionFile],
    *,
    vision: Any | None = None,
    cache: TranscriptionCache | None = None,
    max_concurrency: int | None = None,
) -> list[PageText]:
    """Read text of every page in submission page order (PDF text or cached/live LLM vision)."""
    workers = max(1, max_concurrency or settings.VISION_MAX_CONCURRENCY)
    scheduler = _VisionScheduler(vision, cache, workers) if vision is not None else None
    slots: list[PageSlot] = []
    try:
        for f in sorted(files, key=lambda x: x.file_index):
            if f.content_type == "application/pdf":
                slots.extend(_pdf_pages(f, vision=scheduler, cache=cache))
            elif f.content_type in _IMAGE_TYPES:
                slots.extend(_image_page(f, vision=scheduler, cache=cache))
            else:
                slots.extend(_image_page(f, vision=None, cache=None))
        return [_resolve(slot) for slot in slots]
    finally:
        if scheduler is not None:
            scheduler.close()
