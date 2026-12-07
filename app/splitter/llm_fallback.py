"""
app/splitter/llm_fallback.py
----------------------------
LLM fallback for pages the rules could not classify (M05 §4.3). Batches of up to
SPLITTER_LLM_BATCH_PAGES pages, each truncated to SPLITTER_LLM_MAX_CHARS_PER_PAGE characters.

Every answer is validated: unknown labels, unparseable or low confidence and pages the model did
not return all become UNKNOWN. If the LLM is missing or fails, the pages stay UNKNOWN with
reason "llm_unavailable" and ingestion continues (R-12): a human sees them in the review.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.domain.enums import DocumentType
from app.prompts.splitter import PROMPT_VERSION, SYSTEM_PROMPT, build_user_message
from app.splitter.types import PageText

logger = logging.getLogger(__name__)

_Q = Decimal("0.001")


class LlmPageAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_number: int
    doc_type: str
    confidence: str
    reason: str = Field(default="", max_length=500)


class LlmPageBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pages: list[LlmPageAnswer]


@dataclass(frozen=True)
class LlmVerdict:
    doc_type: DocumentType
    confidence: Decimal
    reason: str  # "llm" when accepted, otherwise why it became UNKNOWN
    detail: str = ""


def _invoke(llm: Any, pages: list[tuple[int, str]]) -> LlmPageBatch:
    from app.services.llm import llm_retry
    from app.services.llm_usage import llm_call_config

    structured = llm.with_structured_output(LlmPageBatch)
    messages = [("system", SYSTEM_PROMPT), ("human", build_user_message(pages))]
    result = llm_retry(structured.invoke)(messages, config=llm_call_config("splitter"))
    if isinstance(result, dict):  # some providers return a dict
        result = LlmPageBatch.model_validate(result)
    return result


def _validate(answer: LlmPageAnswer) -> LlmVerdict:
    try:
        doc_type = DocumentType(answer.doc_type.strip().upper())
    except ValueError:
        return LlmVerdict(DocumentType.UNKNOWN, Decimal("0.000"), "llm_invalid_label")
    try:
        confidence = Decimal(str(answer.confidence).strip()).quantize(_Q)
    except (InvalidOperation, ValueError):
        return LlmVerdict(DocumentType.UNKNOWN, Decimal("0.000"), "llm_invalid_confidence")
    if not Decimal("0") <= confidence <= Decimal("1"):
        return LlmVerdict(DocumentType.UNKNOWN, Decimal("0.000"), "llm_invalid_confidence")
    if doc_type == DocumentType.UNKNOWN or confidence < settings.SPLITTER_MIN_CONFIDENCE:
        return LlmVerdict(DocumentType.UNKNOWN, confidence, "llm_low_confidence")
    return LlmVerdict(doc_type, confidence, "llm", answer.reason[:200])


def classify_unclear_pages(pages: list[PageText], llm: Any | None) -> dict[int, LlmVerdict]:
    """Verdict for every given page, keyed by page_number. Never raises."""
    if not pages:
        return {}
    unavailable = LlmVerdict(DocumentType.UNKNOWN, Decimal("0.000"), "llm_unavailable")
    if llm is None:
        return {p.page_number: unavailable for p in pages}

    verdicts: dict[int, LlmVerdict] = {}
    batch_size = max(1, settings.SPLITTER_LLM_BATCH_PAGES)
    max_chars = settings.SPLITTER_LLM_MAX_CHARS_PER_PAGE
    for start in range(0, len(pages), batch_size):
        batch = pages[start : start + batch_size]
        wanted = {p.page_number for p in batch}
        try:
            snippets = [
                (
                    p.page_number,
                    "\n".join(line.rstrip() for line in p.text.splitlines() if line.strip())[
                        :max_chars
                    ],
                )
                for p in batch
            ]
            result = _invoke(llm, snippets)
        except Exception as exc:
            logger.warning(
                "Splitter LLM failed for pages %s (prompt %s): %s",
                sorted(wanted),
                PROMPT_VERSION,
                type(exc).__name__,
            )
            verdicts.update({n: unavailable for n in wanted})
            continue
        for answer in result.pages:
            # Ignore pages we did not ask about, and only take the first answer per page.
            if answer.page_number in wanted and answer.page_number not in verdicts:
                verdicts[answer.page_number] = _validate(answer)
        for n in wanted - verdicts.keys():
            verdicts[n] = LlmVerdict(DocumentType.UNKNOWN, Decimal("0.000"), "llm_missing")
    return verdicts
