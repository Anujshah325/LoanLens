"""
app/api/routes.py
-----------------
Thin HTTP adapter layer.

Each endpoint does exactly three things:
  1. Parse the incoming request (FastAPI handles this via type annotations)
  2. Delegate to the appropriate service
  3. Return the service result (or map service exceptions to HTTP errors)

All business logic lives in the service layer:
  - app/services/document_service.py   (DocumentIngestionService)
  - app/services/workflow_service.py   (WorkflowOrchestrationService)
  - app/services/audit_service.py      (AuditService)
"""
import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_reviewer, require_role
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.domain.enums import ReviewerRole
from app.models.schemas import WorkflowStartRequest, WorkflowResumeRequest
from app.repositories.reviewers_repo import Reviewer
from app.services.document_service import document_service
from app.services.workflow_service import workflow_orchestration_service
from app.services.audit_service import audit_service

logger = logging.getLogger(__name__)

router = APIRouter()


async def get_checkpointer(request: Request):
    """Return the shared LangGraph checkpointer created during app lifespan (BUG-14)."""
    checkpointer = getattr(request.app.state, "checkpointer", None)
    if checkpointer is not None:
        return checkpointer
    if settings.APP_ENV in {"dev", "test"}:
        checkpointer = MemorySaver()
        request.app.state.checkpointer = checkpointer
        request.app.state.checkpointer_type = "MemorySaver"
        return checkpointer
    raise HTTPException(status_code=503, detail="Workflow checkpointer is not initialized.")


# =====================================================================
# 1. THE EVIDENCE LAYER (Document Ingestion)
# =====================================================================
from pydantic import BaseModel

class PresignedUrlRequest(BaseModel):
    borrower_id: str
    document_type: str = "FINANCIAL_DOCUMENT"
    filename: str = "document.pdf"

class ProcessDocumentRequest(BaseModel):
    s3_key: str
    borrower_id: str
    document_type: str = "FINANCIAL_DOCUMENT"

@router.post("/documents/presigned-url")
@limiter.limit("10/minute")
async def get_presigned_url(
    request: Request,
    body: PresignedUrlRequest,
    db: AsyncSession = Depends(get_db),
    reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.INTAKE)),
):
    """Generates an S3 presigned URL for direct client upload."""
    try:
        return await document_service.generate_upload_url(
            filename=body.filename,
            borrower_id=body.borrower_id,
            document_type=body.document_type,
            db=db,
        )
    except Exception as exc:
        logger.error("Failed to generate presigned URL: %s", exc)
        raise HTTPException(status_code=500, detail="Internal Server Error")

@router.post("/documents/upload-local")
@limiter.limit("10/minute")
async def upload_document_local(
    request: Request,
    borrower_id: str = Form(...),
    document_type: str = Form("FINANCIAL_DOCUMENT"),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.INTAKE)),
):
    """Directly uploads a file to the server (bypasses S3). Useful for local dev."""
    try:
        return await document_service.upload_local(
            file=file,
            borrower_id=borrower_id,
            document_type=document_type,
            db=db,
        )
    except Exception as exc:
        logger.error("Failed to upload local document: %s", exc)
        raise HTTPException(status_code=500, detail="Internal Server Error")

@router.post("/documents/{document_id}/process")
@limiter.limit("10/minute")
async def process_document(
    request: Request,
    document_id: str,
    body: ProcessDocumentRequest,
    reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.INTAKE)),
):
    """Triggers the async parsing pipeline after the client uploads to S3."""
    try:
        return await document_service.process_document(
            document_id=document_id,
            s3_key=body.s3_key,
            borrower_id=body.borrower_id,
            document_type=body.document_type,
        )
    except Exception as exc:
        logger.error("Failed to trigger processing: %s", exc)
        raise HTTPException(status_code=500, detail="Internal Server Error")

@router.get("/documents/{document_id}/status")
async def get_document_status(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    reviewer: Reviewer = Depends(get_current_reviewer),
):
    """Polls the status of the background ingestion task."""
    try:
        return await document_service.get_document_status(document_id, db)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Internal Server Error")


# =====================================================================
# 2. THE GOVERNANCE LAYER (Agent Orchestration)
# =====================================================================
@router.post("/workflows/start", status_code=202)
@limiter.limit("5/minute")
async def start_workflow(
    request: Request,
    body: WorkflowStartRequest,
    db: AsyncSession = Depends(get_db),
    reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER)),
):
    """Enqueues the AI reasoning pipeline in Celery and returns 202 with thread_id."""
    try:
        return await workflow_orchestration_service.enqueue_start(
            borrower_id=body.borrower_id,
            callback_url=str(body.callback_url) if body.callback_url else None,
            db=db,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# =====================================================================
# 3. HUMAN-IN-THE-LOOP (State-Managed Interruptions)
# =====================================================================
@router.get("/workflows/{thread_id}/pending-proposal")
@limiter.limit("30/minute")
async def get_pending_proposal(
    request: Request,
    thread_id: str,
    checkpointer=Depends(get_checkpointer),
    reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER)),
):
    """Retrieves the exact state of the paused AI workflow."""
    try:
        return await workflow_orchestration_service.get_pending_proposal(
            thread_id=thread_id,
            checkpointer=checkpointer,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/workflows/{thread_id}/resume")
@limiter.limit("10/minute")
async def resume_workflow(
    request: Request,
    thread_id: str,
    body: WorkflowResumeRequest,
    checkpointer=Depends(get_checkpointer),
    db: AsyncSession = Depends(get_db),
    reviewer: Reviewer = Depends(require_role(ReviewerRole.UNDERWRITER)),
):
    """Submits the human underwriter's decision and resumes the workflow."""
    try:
        return await workflow_orchestration_service.resume(
            thread_id=thread_id,
            decision=body.decision,
            comments=body.comments,
            reviewer_id=str(reviewer.id),
            checkpointer=checkpointer,
            db=db,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# =====================================================================
# 4. AUDIT & TRACEABILITY (Ledger Access)
# =====================================================================
@router.get("/audit/ledger/{borrower_id}")
async def get_ledger(
    borrower_id: str,
    db: AsyncSession = Depends(get_db),
    reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER)),
):
    """Fetches the complete, tamper-evident history of decisions for a specific borrower."""
    return await audit_service.get_ledger(borrower_id=borrower_id, db=db)


# =====================================================================
# 5. AUDIT CHAIN VERIFICATION
# =====================================================================
@router.get("/audit/verify/{borrower_id}")
@limiter.limit("10/minute")
async def verify_audit_chain(
    request: Request,
    borrower_id: str,
    db: AsyncSession = Depends(get_db),
    reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER)),
):
    """Verifies the cryptographic hash chain for a borrower's audit ledger."""
    try:
        return await audit_service.verify_chain(borrower_id=borrower_id, db=db)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
