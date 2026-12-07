"""
app/splitter/vision.py
----------------------
LLM vision transcription, image normalisation, PDF rasterisation, and per-checksum caching
(M04 §4.1a/§4.2, M05 §4.1/§4.1a, D-032).

All outputs flow into the same deterministic classifier, M06 extractor (pipe-table reader),
and M08/M09 running-balance validation pipeline. Failures degrade cleanly to TextMethod.NONE
so M09 raises FND_DOC_IMAGE_ONLY_PAGES (R-12).
"""

import base64
import io
import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, Protocol

from langchain_core.messages import HumanMessage
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.domain.enums import TextMethod
from app.prompts.vision import PROMPT_VERSION, VISION_SYSTEM_PROMPT, VISION_USER_INSTRUCTION

logger = logging.getLogger(__name__)

MAX_IMAGE_LONG_EDGE_PX = 2400
MIN_VISION_TEXT_CHARS = 20
_Q = Decimal("0.001")
# Signals that describe the transcription itself. Persisted page signals also hold the page's
# classification (reason, scores, duplicate_of_file_id, ...), which must never be re-used.
VISION_SIGNAL_KEYS = frozenset(
    {
        "vision_prompt_version",
        "rotation_applied",
        "illegible_count",
        "is_document_page",
        "low_legibility",
        "vision_error",
    }
)


def vision_only_signals(signals: dict[str, Any] | None) -> dict[str, Any]:
    """The transcription signals from a persisted page's signals (classification keys dropped)."""
    return {k: v for k, v in (signals or {}).items() if k in VISION_SIGNAL_KEYS}


class VisionTranscription(BaseModel):
    """Structured verbatim transcription response (M05 §4.1a)."""

    model_config = ConfigDict(extra="forbid")

    text: str
    legibility: str
    is_document_page: bool = True
    rotation_applied: Literal[0, 90, 180, 270] = 0
    illegible_count: int = Field(default=0, ge=0)


@dataclass(frozen=True)
class CachedTranscription:
    """Normalized page-text outcome produced by vision transcription or cache hit."""

    page_text: str
    char_count: int
    has_text_layer: bool
    text_method: TextMethod
    vision_confidence: Decimal | None = None
    vision_prompt_version: str | None = None
    signals: dict[str, Any] = field(default_factory=dict)


class TranscriptionCache(Protocol):
    """Keyed by `(file_checksum, page_in_file, prompt_version)` to avoid re-running VLM calls."""

    def get(
        self, file_checksum: str, page_in_file: int, prompt_version: str
    ) -> CachedTranscription | None: ...

    def put(
        self,
        file_checksum: str,
        page_in_file: int,
        prompt_version: str,
        value: CachedTranscription,
    ) -> None: ...


class InMemoryTranscriptionCache:
    """In-memory transcription cache pre-populated from Postgres on submission runs or tests."""

    def __init__(self, initial: dict[tuple[str, int, str], CachedTranscription] | None = None):
        self._items: dict[tuple[str, int, str], CachedTranscription] = dict(initial or {})

    def get(
        self, file_checksum: str, page_in_file: int, prompt_version: str
    ) -> CachedTranscription | None:
        return self._items.get((file_checksum, page_in_file, prompt_version))

    def put(
        self,
        file_checksum: str,
        page_in_file: int,
        prompt_version: str,
        value: CachedTranscription,
    ) -> None:
        self._items[(file_checksum, page_in_file, prompt_version)] = value


def prepare_image_png_bytes(image: Image.Image) -> bytes:
    """Normalize EXIF orientation, convert to RGB PNG, and downscale long side <= 2400px."""
    normalized = ImageOps.exif_transpose(image)
    if normalized.mode not in ("RGB", "L"):
        normalized = normalized.convert("RGB")
    elif normalized.mode == "L":
        normalized = normalized.convert("RGB")
    width, height = normalized.size
    longest = max(width, height)
    if longest > MAX_IMAGE_LONG_EDGE_PX:
        scale = MAX_IMAGE_LONG_EDGE_PX / longest
        new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        normalized = normalized.resize(new_size, resampling)
    buf = io.BytesIO()
    normalized.save(buf, format="PNG")
    return buf.getvalue()


def image_file_to_png_bytes(path: Path) -> bytes:
    """Load JPEG/PNG from disk, fix EXIF rotation, downscale if needed, and encode PNG."""
    with Image.open(path) as img:
        return prepare_image_png_bytes(img)


def render_pdf_page_to_png_bytes(pdf_page: Any, dpi: int | None = None) -> bytes:
    """Rasterize one image-only pdfplumber page into normalized PNG bytes."""
    rendered = pdf_page.to_image(resolution=dpi or settings.VISION_RENDER_DPI)
    return prepare_image_png_bytes(rendered.original)


def _invoke_vision(llm: Any, png_bytes: bytes) -> VisionTranscription:
    from app.services.llm import llm_retry
    from app.services.llm_usage import llm_call_config

    b64 = base64.b64encode(png_bytes).decode("ascii")
    structured = llm.with_structured_output(VisionTranscription)
    messages = [
        ("system", VISION_SYSTEM_PROMPT),
        HumanMessage(
            content=[
                {"type": "text", "text": VISION_USER_INSTRUCTION},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ]
        ),
    ]
    result = llm_retry(structured.invoke)(messages, config=llm_call_config("vision"))
    if isinstance(result, dict):
        result = VisionTranscription.model_validate(result)
    return result


def transcribe_image_page(
    png_bytes: bytes,
    *,
    vision_llm: Any | None,
    cache: TranscriptionCache | None = None,
    file_checksum: str = "",
    page_in_file: int = 1,
) -> CachedTranscription:
    """Transcribe one page image via cache or `vision_llm`. Never raises into ingestion."""
    if cache is not None and file_checksum:
        cached = cache.get(file_checksum, page_in_file, PROMPT_VERSION)
        if cached is not None:
            return cached

    if not settings.ENABLE_VISION or vision_llm is None:
        return CachedTranscription(
            page_text="",
            char_count=0,
            has_text_layer=False,
            text_method=TextMethod.NONE,
            signals={"reason": "image_only"},
        )

    try:
        parsed = _invoke_vision(vision_llm, png_bytes)
        legibility = Decimal(str(parsed.legibility).strip()).quantize(_Q)
        if not Decimal("0") <= legibility <= Decimal("1"):
            raise InvalidOperation("legibility out of range")
    except Exception as exc:
        logger.warning(
            "Vision transcription failed for page %d (prompt %s): %s",
            page_in_file,
            PROMPT_VERSION,
            type(exc).__name__,
        )
        return CachedTranscription(
            page_text="",
            char_count=0,
            has_text_layer=False,
            text_method=TextMethod.NONE,
            signals={"reason": "unreadable_image", "vision_error": type(exc).__name__},
        )

    text = parsed.text or ""
    char_count = len(text.strip())
    low_legibility = (
        legibility < settings.VISION_MIN_CONFIDENCE
        or parsed.illegible_count > 0
        or not parsed.is_document_page
    )
    signals: dict[str, Any] = {
        "vision_prompt_version": PROMPT_VERSION,
        "rotation_applied": parsed.rotation_applied,
        "illegible_count": parsed.illegible_count,
        "is_document_page": parsed.is_document_page,
    }
    if low_legibility:
        signals["low_legibility"] = True

    readable = char_count >= MIN_VISION_TEXT_CHARS and parsed.is_document_page
    outcome = CachedTranscription(
        page_text=text if readable else "",
        char_count=char_count if readable else 0,
        has_text_layer=readable,
        text_method=TextMethod.LLM_VISION if readable else TextMethod.NONE,
        vision_confidence=legibility,
        vision_prompt_version=PROMPT_VERSION,
        signals=signals if readable else {**signals, "reason": "unreadable_image"},
    )
    if cache is not None and file_checksum and readable:
        cache.put(file_checksum, page_in_file, PROMPT_VERSION, outcome)
    return outcome
