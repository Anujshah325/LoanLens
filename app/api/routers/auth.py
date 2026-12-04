"""
app/api/routers/auth.py
-----------------------
Caller identity endpoint for authenticated workbench sessions (M02, FQ-1).
"""

from fastapi import APIRouter, Depends, Request

from app.api.deps import require_role
from app.core.config import settings
from app.core.rate_limit import limiter
from app.domain.enums import ReviewerRole
from app.repositories.reviewers_repo import Reviewer
from app.services.reviewer_service import serialize_reviewer

router = APIRouter(prefix="/auth", tags=["auth"])

_ANY_ROLE = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER, ReviewerRole.INTAKE))


@router.get("/me")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_authenticated_me(
    request: Request,
    reviewer: Reviewer = _ANY_ROLE,
):
    """Return the authenticated caller's public reviewer profile and role."""
    return serialize_reviewer(reviewer)
