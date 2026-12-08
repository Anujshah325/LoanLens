"""
scripts/bedrock_smoke.py
------------------------
Quick check that each Bedrock model works the way LoanLens uses it (D-073):
  1. plain text reply, 2. structured output (with_structured_output), 3. image input (vision).
Synthetic data only (R-17). The API key is read by the app settings from .env and is never
printed. Costs a few cents at most.

    uv run python -m scripts.bedrock_smoke
    uv run python -m scripts.bedrock_smoke --models nvidia.nemotron-super-3-120b
"""

import argparse
import base64
import sys
import time
from pathlib import Path

from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

from app.core.config import settings
from app.services.llm import _bedrock_model

DEFAULT_MODELS = [
    "nvidia.nemotron-super-3-120b",
    "nvidia.nemotron-nano-12b-v2",
    "google.gemma-3-12b-it",
]
SAMPLE_IMAGE = Path("synth/output/ci_v1/case_0004_files/application_form.png")


class PageLabel(BaseModel):
    page: int
    type: str = Field(description="BANK_STATEMENT, GST_RETURN, ITR, APPLICATION_FORM or OTHER")
    confidence: float


class PageLabels(BaseModel):
    pages: list[PageLabel]


class FormRead(BaseModel):
    document_type: str
    business_name: str | None
    requested_amount: str | None = Field(description="Exactly as printed")


def _run(label: str, fn) -> None:
    start = time.perf_counter()
    try:
        result = fn()
        ms = int((time.perf_counter() - start) * 1000)
        print(f"  OK   {label:12s} {ms:6d} ms  {str(result)[:160]}")
    except Exception as exc:  # report and continue with the next test
        msg = str(exc).replace(settings.AWS_BEARER_TOKEN_BEDROCK or "\0", "***")
        print(f"  FAIL {label:12s} {type(exc).__name__}: {msg[:220]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", nargs="*", default=DEFAULT_MODELS)
    parser.add_argument("--image", type=Path, default=SAMPLE_IMAGE)
    args = parser.parse_args()

    if not settings.AWS_BEARER_TOKEN_BEDROCK:
        print("AWS_BEARER_TOKEN_BEDROCK is not set in .env")
        return 2
    print(f"Region: {settings.BEDROCK_REGION}")
    image_b64 = base64.b64encode(args.image.read_bytes()).decode() if args.image.exists() else None

    for model_id in args.models:
        print(f"\n{model_id}")
        llm = _bedrock_model(model_id)
        _run("text", lambda llm=llm: llm.invoke("Reply with exactly one word: ready").content)
        _run(
            "structured",
            lambda llm=llm: llm.with_structured_output(PageLabels).invoke(
                "Label each page. Page 1: 'Statement of Account | Opening Balance 10,000.00 | "
                "Date Narration Debit Credit Balance'. Page 2: 'Application for Working "
                "Capital Loan | Business name: Sample Traders | Requested amount: 500000'."
            ),
        )
        if image_b64:
            _run(
                "vision",
                lambda llm=llm: llm.with_structured_output(FormRead).invoke(
                    [
                        HumanMessage(
                            content=[
                                {
                                    "type": "text",
                                    "text": "Read this page. Copy numbers exactly as printed; "
                                    "use null if unreadable.",
                                },
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:image/png;base64,{image_b64}"},
                                },
                            ]
                        )
                    ]
                ),
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
