"""
app/services/document_service.py
---------------------------------
Service layer for document ingestion.

Encapsulates the entire upload-to-database pipeline:
  1. Validate magic bytes (%PDF-)
  2. Enforce file size limit
  3. Write file to disk with UUID-based filename
  4. Parse PDF in a thread-pool executor (non-blocking)
  5. Save structured evidence to the database
  6. Clean up orphaned files on failure

The router should never touch file I/O, parsing, or database writes directly.
It calls `DocumentIngestionService.ingest(...)` and returns the result.
"""
import asyncio
import logging
import os
import uuid
from decimal import Decimal
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import save_document_evidence
from app.services.parser import parse_financial_evidence

logger = logging.getLogger(__name__)

UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Maximum allowed upload size (20 MB).
MAX_UPLOAD_SIZE = 20 * 1024 * 1024


def _make_json_safe(data: Any) -> Any:
    """
    Recursively converts non-JSON-serializable types (Decimal, date, datetime)
    to their string equivalents so the dict can be safely stored in a JSONB column.
    """
    if isinstance(data, dict):
        return {k: _make_json_safe(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_make_json_safe(v) for v in data]
    if isinstance(data, Decimal):
        return str(data)
    if isinstance(data, (date, datetime)):
        return data.isoformat()
    return data


class DocumentIngestionService:
    """
    Stateless service — all dependencies are passed as method arguments.
    This makes it trivially testable (no mocking of `self` state required).
    """

    @staticmethod
    async def ingest(
        *,
        file_bytes: bytes,
        filename: str,
        borrower_id: str,
        document_type: str,
        db: AsyncSession,
    ) -> dict:
        """
        Full upload-to-database pipeline.

        Args:
            file_bytes: Raw bytes of the uploaded file.
            filename: Original filename from the client (used for logging only).
            borrower_id: Explicit borrower identifier from the caller.
            document_type: Classification of the document.
            db: An active async database session.

        Returns:
            dict with document_id, borrower_id, and extracted payload.

        Raises:
            ValueError: If the file fails validation (not a PDF or too large).
            RuntimeError: If parsing or database save fails.
        """
        # --- Step 1: Validate file size ---
        if len(file_bytes) > MAX_UPLOAD_SIZE:
            raise ValueError(
                f"File exceeds {MAX_UPLOAD_SIZE // (1024 * 1024)}MB limit."
            )

        # --- Step 2: Validate magic bytes ---
        # PDF files always start with "%PDF-" (hex 25 50 44 46 2D).
        # Checking this instead of the client-supplied Content-Type header
        # prevents spoofed uploads (e.g. executables renamed to .pdf).
        if not file_bytes[:5] == b"%PDF-":
            raise ValueError("File is not a valid PDF.")

        # --- Step 3: Write to disk with a secure UUID filename ---
        file_id = str(uuid.uuid4())
        secure_filename = f"{file_id}.pdf"
        file_path = os.path.join(UPLOAD_DIR, secure_filename)

        try:
            with open(file_path, "wb") as buffer:
                buffer.write(file_bytes)
        except Exception as exc:
            logger.error("Failed to save file '%s': %s", filename, exc)
            raise RuntimeError("Internal server error while saving document.") from exc

        # --- Step 4: Parse PDF (blocking I/O → executor) ---
        try:
            loop = asyncio.get_event_loop()
            extracted_evidence = await loop.run_in_executor(
                None,
                parse_financial_evidence,
                file_path,
            )
        except Exception as exc:
            logger.error("PDF parsing error for '%s': %s", filename, exc)
            # Clean up orphaned file before raising.
            if os.path.exists(file_path):
                os.remove(file_path)
            raise RuntimeError("Internal server error during document parsing.") from exc

        # --- Step 5: Save to database ---
        try:
            doc = await save_document_evidence(
                session=db,
                borrower_id=borrower_id,
                document_type=document_type,
                file_path=file_path,
                structured_data=_make_json_safe(extracted_evidence),
            )
        except Exception as exc:
            logger.exception("Failed to save document evidence for '%s': %s", borrower_id, exc)
            raise RuntimeError("Database error during evidence save.") from exc

        return {
            "document_id": str(doc.id),
            "borrower_id": borrower_id,
            "payload": extracted_evidence,
        }


# Module-level singleton — stateless, so a single instance is fine.
document_service = DocumentIngestionService()
