import re
from pathlib import Path
from decimal import Decimal
from typing import Dict, Any

try:
    import pypdf
except ImportError:
    pypdf = None


def extract_text_from_pdf(pdf_path: str) -> str:
    """
    Extracts the full raw text from a PDF using pypdf.
    Raises RuntimeError on parse failure; FileNotFoundError if the path is invalid.
    """
    if pypdf is None:
        raise ImportError("pypdf is not installed. Run: uv add pypdf")

    path = Path(pdf_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {pdf_path}")

    text_content = ""
    try:
        with open(pdf_path, "rb") as f:
            reader = pypdf.PdfReader(f)
            for page in reader.pages:
                extracted = page.extract_text()
                if extracted:
                    text_content += extracted + "\n"
    except Exception as exc:
        raise RuntimeError(f"pypdf failed to parse '{path.name}': {exc}") from exc

    return text_content


def _parse_amount(raw: str) -> Decimal | None:
    """Strips currency symbols and commas, then parses to Decimal. Returns None on failure."""
    try:
        cleaned = re.sub(r"[₹$,\s]", "", raw)
        return Decimal(cleaned)
    except Exception:
        return None


def parse_financial_evidence(pdf_path: str) -> Dict[str, Any]:
    """
    Extracts structured financial evidence from a PDF for the GovernanceAI pipeline.

    Strategy
    --------
    1. Extract full text via pypdf (fast, CPU-only, no ML models).
    2. Run targeted regex patterns to find revenue and expense totals.
    3. Return a dict that conforms to the FinancialEvidence Pydantic schema.

    The full raw text is stored in extracted_entities["full_markdown"] so the
    downstream LLM agents (Cross-Examiner, Proposal Generator) can reason over
    the complete document rather than only pre-parsed fields.

    Note: The regex heuristics deliberately only capture a best-effort numeric
    summary. The LLM agents are the authoritative source of financial reasoning.
    """
    text_content = extract_text_from_pdf(pdf_path)
    path = Path(pdf_path)

    # --- Revenue extraction ---
    # Matches patterns like "Total Revenue  1,50,000" or "Revenue: ₹50,000.00"
    # Handles both USD ($) and INR (₹) currency symbols.
    revenue_match = re.search(
        r"(?i)(?:total\s+)?revenue[\s:₹$]*([0-9][0-9,]*\.?[0-9]*)",
        text_content,
    )
    total_revenue = _parse_amount(revenue_match.group(1)) if revenue_match else None

    # --- Expense extraction ---
    expense_match = re.search(
        r"(?i)(?:total\s+)?expenses?[\s:₹$]*([0-9][0-9,]*\.?[0-9]*)",
        text_content,
    )
    total_expenses = _parse_amount(expense_match.group(1)) if expense_match else None

    # Derive net income only if both figures were successfully extracted.
    net_income = (
        (total_revenue - total_expenses)
        if total_revenue is not None and total_expenses is not None
        else None
    )

    return {
        "document_id": path.stem,
        "source_file": path.name,
        "extracted_entities": {"full_markdown": text_content},
        "total_revenue": total_revenue,
        "total_expenses": total_expenses,
        "net_income": net_income,
    }


# ---------------------------------------------------------------------------
# Backward-compatibility alias
# Routes imports this name. Retained so existing imports don't break.
# TODO: update routes.py import to use parse_financial_evidence directly.
# ---------------------------------------------------------------------------
extract_financial_data_docling = parse_financial_evidence
