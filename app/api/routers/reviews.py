"""
app/api/routers/reviews.py
--------------------------
Thin HTTP adapters for Underwriter Review Data & Human Decisions (M13, API_SPEC §2.4–2.5).
"""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.domain.enums import (
    DecisionType,
    FindingSource,
    ReviewerRole,
    Severity,
    TxnCategory,
    TxnDirection,
)
from app.domain.models import SafeInputModel
from app.repositories.reviewers_repo import Reviewer
from app.services.decision_service import submit_decision
from app.services.review_package import (
    get_findings_payload,
    get_manifest_payload,
    get_memo_payload,
    get_metrics_payload,
    get_page_evidence_payload,
    get_review_package_payload,
    get_transactions_payload,
)

router = APIRouter(prefix="/applications", tags=["reviews"])

_REVIEW_READER = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER))
_UNDERWRITER_ONLY = Depends(require_role(ReviewerRole.UNDERWRITER))


class DecisionSubmitRequest(SafeInputModel):
    model_config = ConfigDict(extra="forbid")

    decision: DecisionType
    comments: str | None = Field(default=None, max_length=2000)
    analysis_run_id: uuid.UUID


@router.get("/{application_id}/review")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_application_review_package(
    request: Request,
    application_id: uuid.UUID,
    analysis_run_id: Annotated[uuid.UUID | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _REVIEW_READER,
):
    """Fetch the consolidated Underwriter Review Package (M13 §4.1)."""
    return await get_review_package_payload(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )


@router.get("/{application_id}/manifest")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_application_manifest(
    request: Request,
    application_id: uuid.UUID,
    analysis_run_id: Annotated[uuid.UUID | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _REVIEW_READER,
):
    """Fetch the classified/extracted document manifest for an application run."""
    return await get_manifest_payload(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )


@router.get("/{application_id}/metrics")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_application_metrics(
    request: Request,
    application_id: uuid.UUID,
    analysis_run_id: Annotated[uuid.UUID | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _REVIEW_READER,
):
    """Fetch deterministic aggregate and monthly metrics for an analysis run."""
    return await get_metrics_payload(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )


@router.get("/{application_id}/findings")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_application_findings(
    request: Request,
    application_id: uuid.UUID,
    analysis_run_id: Annotated[uuid.UUID | None, Query()] = None,
    severity: Annotated[Severity | None, Query()] = None,
    source: Annotated[FindingSource | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _REVIEW_READER,
):
    """List findings ordered CRITICAL -> LOW with optional severity/source filters."""
    return await get_findings_payload(
        db,
        application_id=application_id,
        reviewer=reviewer,
        analysis_run_id=analysis_run_id,
        severity=str(severity) if severity is not None else None,
        source=str(source) if source is not None else None,
    )


@router.get("/{application_id}/transactions")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_application_transactions(
    request: Request,
    application_id: uuid.UUID,
    analysis_run_id: Annotated[uuid.UUID | None, Query()] = None,
    category: Annotated[TxnCategory | None, Query()] = None,
    direction: Annotated[TxnDirection | None, Query()] = None,
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _REVIEW_READER,
):
    """Paginate bank transactions paired with per-run classification labels."""
    return await get_transactions_payload(
        db,
        application_id=application_id,
        reviewer=reviewer,
        analysis_run_id=analysis_run_id,
        category=str(category) if category is not None else None,
        direction=str(direction) if direction is not None else None,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        cursor=cursor,
    )


@router.get("/{application_id}/pages/{page_number}")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_application_page_evidence(
    request: Request,
    application_id: uuid.UUID,
    page_number: int,
    analysis_run_id: Annotated[uuid.UUID | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _REVIEW_READER,
):
    """Fetch verbatim extracted/transcribed page text and classification provenance."""
    return await get_page_evidence_payload(
        db,
        application_id=application_id,
        reviewer=reviewer,
        page_number=page_number,
        analysis_run_id=analysis_run_id,
    )


@router.get("/{application_id}/memo")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_application_memo(
    request: Request,
    application_id: uuid.UUID,
    analysis_run_id: Annotated[uuid.UUID | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _REVIEW_READER,
):
    """Fetch the latest draft or final deterministic credit memo for the analysis run."""
    return await get_memo_payload(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )


@router.post("/{application_id}/decision", status_code=202)
@limiter.limit(settings.RATE_LIMIT_DECISION)
async def post_application_decision(
    request: Request,
    application_id: uuid.UUID,
    body: DecisionSubmitRequest,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _UNDERWRITER_ONLY,
):
    """Submit an UNDERWRITER decision and resume the analysis workflow (M13 §4.2)."""
    return await submit_decision(
        db,
        application_id=application_id,
        reviewer=reviewer,
        decision=body.decision,
        comments=body.comments,
        analysis_run_id=body.analysis_run_id,
    )
