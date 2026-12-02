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
from fastapi import UploadFile

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import save_document_evidence, DocumentEvidence
from app.core.storage import generate_presigned_post

logger = logging.getLogger(__name__)

UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Maximum allowed upload size (20 MB).
MAX_UPLOAD_SIZE = 20 * 1024 * 1024

def _make_json_safe(data: Any) -> Any:
    """Recursively converts non-JSON-serializable types for JSONB column."""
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
    @staticmethod
    async def generate_upload_url(
        *,
        filename: str,
        borrower_id: str,
        document_type: str,
        db: AsyncSession,
    ) -> dict:
        """
        Creates a DB entry and returns an S3 presigned URL.
        The client uploads to this URL, then calls process_document.
        """
        doc_id = uuid.uuid4()
        s3_key = f"{borrower_id}/{doc_id}.pdf"
        
        # Save a placeholder with status PROCESSING
        doc = await save_document_evidence(
            session=db,
            borrower_id=borrower_id,
            document_type=document_type,
            file_path=None,
            structured_data=None,
            status="PROCESSING",
            doc_id=doc_id,
        )
        
        presigned_post = generate_presigned_post(object_name=s3_key)
        
        return {
            "document_id": str(doc.id),
            "borrower_id": borrower_id,
            "presigned_post": presigned_post,
            "s3_key": s3_key,
        }

    @staticmethod
    async def upload_local(
        *,
        file: UploadFile,
        borrower_id: str,
        document_type: str,
        db: AsyncSession,
    ) -> dict:
        """
        Takes an uploaded file directly, saves it locally, and triggers the Celery task without S3.
        Useful for local development before an AWS account is provisioned.
        """
        doc_id = uuid.uuid4()
        
        # Save a placeholder with status PROCESSING
        doc = await save_document_evidence(
            session=db,
            borrower_id=borrower_id,
            document_type=document_type,
            file_path=None,
            structured_data=None,
            status="PROCESSING",
            doc_id=doc_id,
        )
        
        # Save file to disk
        file_path = os.path.join(UPLOAD_DIR, f"{doc_id}.pdf")
        with open(file_path, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                f.write(chunk)
                
        # Trigger celery task with s3_key=None
        from app.worker import process_document_task
        process_document_task.delay(str(doc_id), borrower_id, document_type, None)
        
        return {
            "document_id": str(doc.id),
            "borrower_id": borrower_id,
            "status": "PROCESSING"
        }

    @staticmethod
    async def process_document(
        *,
        document_id: str,
        s3_key: str,
        borrower_id: str,
        document_type: str,
    ) -> dict:
        """
        Triggers the Celery task to download, validate, and parse the document.
        """
        from app.worker import process_document_task
        process_document_task.delay(document_id, borrower_id, document_type, s3_key)
        return {"status": "PROCESSING", "document_id": document_id}

    @staticmethod
    async def get_document_status(document_id: str, db: AsyncSession) -> dict:
        """Returns the processing status of a document."""
        stmt = select(DocumentEvidence).where(DocumentEvidence.id == uuid.UUID(document_id))
        result = await db.execute(stmt)
        doc = result.scalar_one_or_none()
        
        if not doc:
            raise LookupError(f"Document {document_id} not found.")
            
        return {
            "document_id": str(doc.id),
            "status": doc.status,
            "borrower_id": doc.borrower_id,
            "extracted_at": doc.extracted_at.isoformat() if doc.extracted_at else None
        }

document_service = DocumentIngestionService()
