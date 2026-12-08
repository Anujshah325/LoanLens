"""
app/api/routers/auth.py
-----------------------
Caller identity and dev-only quick-login endpoints (M02, FQ-1).
"""

from fastapi import APIRouter, Depends, Request
from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.config import settings
from app.core.database import get_db
from app.core.errors import NotFoundError
from app.core.rate_limit import limiter
from app.domain.enums import ReviewerRole
from app.domain.models import SafeInputModel
from app.repositories.reviewers_repo import Reviewer
from app.services.reviewer_service import issue_dev_operator_session, serialize_reviewer

router = APIRouter(prefix="/auth", tags=["auth"])

_ANY_ROLE = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER, ReviewerRole.INTAKE))


class DevLoginRequest(SafeInputModel):
    model_config = ConfigDict(extra="forbid")

    role: ReviewerRole


@router.get("/me")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_authenticated_me(
    request: Request,
    reviewer: Reviewer = _ANY_ROLE,
):
    """Return the authenticated caller's public reviewer profile and role."""
    return serialize_reviewer(reviewer)


@router.get("/dev-mode")
@limiter.limit(settings.RATE_LIMIT_READ)
async def get_dev_mode(request: Request):
    """Report whether passwordless dev role quick-login is active on this backend."""
    return {"dev_quick_login": settings.dev_login_enabled}


@router.post("/dev-login")
@limiter.limit(settings.RATE_LIMIT_DEV_LOGIN)
async def post_dev_login(
    request: Request,
    payload: DevLoginRequest,
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Issue a fresh ephemeral operator key for a chosen role (ENABLE_DEV_LOGIN and
    APP_ENV=='dev' only). Re-issuing rotates that role's key, ending its earlier sessions."""
    if not settings.dev_login_enabled:
        raise NotFoundError("Dev quick-login is disabled.")
    reviewer, plaintext_key = await issue_dev_operator_session(db, role=payload.role)
    return {
        "api_key": plaintext_key,
        "reviewer": serialize_reviewer(reviewer),
    }
