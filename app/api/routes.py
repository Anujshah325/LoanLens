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
from sqlalchemy.ext.asyncio import AsyncSession
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.core.security import verify_api_key
from app.models.schemas import WorkflowStartRequest, WorkflowResumeRequest
from app.services.document_service import document_service
from app.services.workflow_service import workflow_orchestration_service
from app.services.audit_service import audit_service

logger = logging.getLogger(__name__)

router = APIRouter()


async def get_checkpointer():
    """Yields a LangGraph checkpointer connected via SSL + TCP keepalive."""
    async with AsyncPostgresSaver.from_conn_string(settings.langgraph_database_url) as checkpointer:
        yield checkpointer


# =====================================================================
# 1. THE EVIDENCE LAYER (Document Ingestion)
# =====================================================================
@router.post("/documents/upload")
@limiter.limit("10/minute")
async def upload_document(
    request: Request,
    file: UploadFile = File(...),
    borrower_id: str = Form(..., description="The unique identifier of the borrower this document belongs to."),
    document_type: str = Form(default="FINANCIAL_DOCUMENT", description="Type of document (e.g., BANK_STATEMENT, GST_RETURN)."),
    db: AsyncSession = Depends(get_db),
    reviewer_id: str = Depends(verify_api_key),
):
    """Accepts a raw financial PDF, parses it, and stores structured evidence."""
    contents = await file.read()
    try:
        return await document_service.ingest(
            file_bytes=contents,
            filename=file.filename or "unknown.pdf",
            borrower_id=borrower_id,
            document_type=document_type,
            db=db,
        )
    except ValueError as exc:
        # ValueError = validation failure (bad magic bytes or oversized file)
        status = 400 if "valid PDF" in str(exc) else 413
        raise HTTPException(status_code=status, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# =====================================================================
# 2. THE GOVERNANCE LAYER (Agent Orchestration)
# =====================================================================
@router.post("/workflows/start")
@limiter.limit("5/minute")
async def start_workflow(
    request: Request,
    body: WorkflowStartRequest,
    checkpointer: AsyncPostgresSaver = Depends(get_checkpointer),
    reviewer_id: str = Depends(verify_api_key),
):
    """Triggers the AI reasoning agents to evaluate the extracted evidence."""
    try:
        return await workflow_orchestration_service.start(
            borrower_id=body.borrower_id,
            callback_url=str(body.callback_url) if body.callback_url else None,
            checkpointer=checkpointer,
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
    checkpointer: AsyncPostgresSaver = Depends(get_checkpointer),
    reviewer_id: str = Depends(verify_api_key),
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
    checkpointer: AsyncPostgresSaver = Depends(get_checkpointer),
    db: AsyncSession = Depends(get_db),
    reviewer_id: str = Depends(verify_api_key),
):
    """Submits the human underwriter's decision and resumes the workflow."""
    try:
        return await workflow_orchestration_service.resume(
            thread_id=thread_id,
            decision=body.decision,
            comments=body.comments,
            reviewer_id=reviewer_id,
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
    reviewer_id: str = Depends(verify_api_key),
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
    reviewer_id: str = Depends(verify_api_key),
):
    """Verifies the cryptographic hash chain for a borrower's audit ledger."""
    try:
        return await audit_service.verify_chain(borrower_id=borrower_id, db=db)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
