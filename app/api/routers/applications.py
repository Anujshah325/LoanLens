"""
app/api/routers/applications.py
-------------------------------
Thin HTTP adapter for Loan Applications (M03, API_SPEC §2.2).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.domain.enums import ApplicationStatus, ReviewerRole
from app.domain.models import ApplicationView, LoanApplicationCreate, LoanApplicationPatch
from app.repositories.reviewers_repo import Reviewer
from app.services.application_service import (
    create_application,
    get_application_view,
    list_applications_view,
    patch_application,
    retry_application,
)

router = APIRouter(prefix="/applications", tags=["applications"])

_INTAKE_OR_ADMIN = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.INTAKE))
_ANY_ROLE = Depends(
    require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER, ReviewerRole.INTAKE)
)


@router.post("", status_code=201, response_model=ApplicationView)
@limiter.limit(settings.RATE_LIMIT_CREATE_APPLICATION)
async def create_loan_application(
    request: Request,
    body: LoanApplicationCreate,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Create a new MSME loan application in DRAFT status."""
    return await create_application(db, reviewer=reviewer, data=body)


@router.get("")
@limiter.limit("120/minute")
async def list_loan_applications(
    request: Request,
    status: Annotated[ApplicationStatus | None, Query()] = None,
    policy_profile_key: Annotated[str | None, Query()] = None,
    min_tier: Annotated[int | None, Query(ge=1, le=4)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _ANY_ROLE,
):
    """List applications (INTAKE sees own; IN_REVIEW sorted tier desc, oldest first)."""
    items, next_cursor = await list_applications_view(
        db,
        reviewer=reviewer,
        status=status,
        policy_profile_key=policy_profile_key,
        min_tier=min_tier,
        limit=limit,
        cursor=cursor,
    )
    return {
        "items": [item.model_dump(mode="json") for item in items],
        "next_cursor": next_cursor,
    }


@router.get("/{application_id}", response_model=ApplicationView)
@limiter.limit("120/minute")
async def get_loan_application(
    request: Request,
    application_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _ANY_ROLE,
):
    """Fetch a single loan application."""
    return await get_application_view(db, application_id=application_id, reviewer=reviewer)


@router.patch("/{application_id}", response_model=ApplicationView)
@limiter.limit("30/minute")
async def patch_loan_application(
    request: Request,
    application_id: uuid.UUID,
    body: LoanApplicationPatch,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Update declared figures on a DRAFT application."""
    return await patch_application(
        db, application_id=application_id, reviewer=reviewer, patch=body
    )


@router.post("/{application_id}/retry", status_code=202)
@limiter.limit("30/minute")
async def retry_loan_application(
    request: Request,
    application_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _INTAKE_OR_ADMIN,
):
    """Re-enqueue processing of the latest submission for a FAILED application."""
    return await retry_application(db, application_id=application_id, reviewer=reviewer)
