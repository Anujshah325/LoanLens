import re
import os
import json
import uuid
import logging
from pathlib import Path
from decimal import Decimal
from typing import Dict, Any, List

try:
    import pdfplumber
except ImportError:
    pdfplumber = None

logger = logging.getLogger(__name__)

# Temporary local storage for chunks before we upload to S3.
CHUNKS_DIR = "uploads/chunks"
os.makedirs(CHUNKS_DIR, exist_ok=True)

def _parse_amount(raw: str) -> Decimal | None:
    """Strips currency symbols and commas, then parses to Decimal. Returns None on failure."""
    try:
        cleaned = re.sub(r"[₹$,\s]", "", raw)
        return Decimal(cleaned)
    except Exception:
        return None

def extract_hierarchical_chunks(pdf_path: str) -> List[str]:
    """
    Extracts text and tables using pdfplumber and splits into logical sections.
    Saves chunks to JSON files and returns a list of file paths (simulating S3 pointers).
    """
    if pdfplumber is None:
        raise ImportError("pdfplumber is not installed. Run: uv add pdfplumber")

    chunks = []
    current_chunk_text = ""
    current_section = "General"
    chunk_index = 0
    document_id = Path(pdf_path).stem

    # Keywords that might indicate a new section in a financial doc
    section_keywords = [
        "INCOME STATEMENT",
        "BALANCE SHEET",
        "CASH FLOW",
        "NOTES TO",
        "MANAGEMENT'S DISCUSSION"
    ]

    def save_chunk(text, section, idx):
        if not text.strip():
            return None
        chunk_data = {
            "chunk_index": idx,
            "section_title": section,
            "text": text,
        }
        chunk_filename = f"{document_id}_chunk_{idx}.json"
        chunk_path = os.path.join(CHUNKS_DIR, chunk_filename)
        with open(chunk_path, "w", encoding="utf-8") as f:
            json.dump(chunk_data, f, indent=2)
        return chunk_path # In production, this would be an s3:// URL

    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                # layout=True preserves spatial layout which helps LLMs read tables
                page_text = page.extract_text(layout=True) or ""
                
                # Check for section boundaries
                upper_text = page_text.upper()
                found_new_section = False
                for keyword in section_keywords:
                    if keyword in upper_text[:500]: # Check top of page
                        if current_chunk_text:
                            path = save_chunk(current_chunk_text, current_section, chunk_index)
                            if path:
                                chunks.append(path)
                            chunk_index += 1
                        current_section = keyword
                        current_chunk_text = page_text
                        found_new_section = True
                        break
                
                if not found_new_section:
                    current_chunk_text += "\n" + page_text

            # Save the last chunk
            if current_chunk_text:
                path = save_chunk(current_chunk_text, current_section, chunk_index)
                if path:
                    chunks.append(path)

    except Exception as exc:
        raise RuntimeError(f"pdfplumber failed to parse '{pdf_path}': {exc}") from exc

    return chunks

def extract_fast_path_text(pdf_path: str) -> str:
    """Extracts raw text for the 1-page fast path using pdfplumber."""
    text_content = ""
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            extracted = page.extract_text(layout=True)
            if extracted:
                text_content += extracted + "\n"
    return text_content

def parse_financial_evidence(pdf_path: str) -> Dict[str, Any]:
    """
    Extracts structured financial evidence.
    Routes to fast-path regex if small, or hierarchical chunking if large.
    """
    path = Path(pdf_path)
    
    # Check page count to decide routing
    page_count = 0
    if pdfplumber is not None:
        with pdfplumber.open(pdf_path) as pdf:
            page_count = len(pdf.pages)
            
    is_large_doc = page_count > 3 # arbitrary threshold for prototyping
    
    total_revenue = None
    total_expenses = None
    net_income = None
    extracted_entities = {}

    if not is_large_doc:
        # Fast path for small documents
        logger.info("Document is %d pages. Using regex fast-path.", page_count)
        text_content = extract_fast_path_text(pdf_path)
        extracted_entities["full_markdown"] = text_content
        
        revenue_match = re.search(r"(?i)(?:total\s+)?revenue[\s:₹$]*([0-9][0-9,]*\.?[0-9]*)", text_content)
        total_revenue = _parse_amount(revenue_match.group(1)) if revenue_match else None

        expense_match = re.search(r"(?i)(?:total\s+)?expenses?[\s:₹$]*([0-9][0-9,]*\.?[0-9]*)", text_content)
        total_expenses = _parse_amount(expense_match.group(1)) if expense_match else None

        net_income = (total_revenue - total_expenses) if (total_revenue and total_expenses) else None
    else:
        # Large document path
        logger.info("Document is %d pages. Using hierarchical chunking.", page_count)
        chunk_paths = extract_hierarchical_chunks(pdf_path)
        extracted_entities["chunks"] = chunk_paths
        extracted_entities["is_large_doc"] = True

    return {
        "document_id": path.stem,
        "source_file": path.name,
        "extracted_entities": extracted_entities,
        "total_revenue": total_revenue,
        "total_expenses": total_expenses,
        "net_income": net_income,
    }
