"""
app/api/routers/policies.py
---------------------------
Read-only policy profile endpoints (M11, API_SPEC §2.7). Profiles are edited as YAML files and
deployed; there is no write API in the MVP.
"""

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.database import get_db
from app.core.errors import NotFoundError, PolicyProfileNotFoundError
from app.core.rate_limit import limiter
from app.domain.enums import ReviewerRole
from app.repositories.reviewers_repo import Reviewer
from app.services.policy_service import (
    get_active_profile,
    get_profile_version,
    list_active_profiles,
)

router = APIRouter(prefix="/policies", tags=["policies"])
_ANY_ROLE = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER, ReviewerRole.INTAKE))


@router.get("")
@limiter.limit("120/minute")
async def list_policies(
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _ANY_ROLE,
):
    """Active profiles with the fields intake needs to pick one."""
    items = []
    for row, spec in await list_active_profiles(db):
        items.append(
            {
                "profile_key": row.profile_key,
                "version": row.version,
                "name": row.name,
                "ticket_size": {"min": str(spec.ticket_size.min), "max": str(spec.ticket_size.max)},
                "tenure_months": {"min": spec.tenure_months.min, "max": spec.tenure_months.max},
                "required_documents": [str(d.type) for d in spec.required_documents],
            }
        )
    return {"items": items}


@router.get("/{profile_key}")
@limiter.limit("120/minute")
async def get_policy(
    request: Request,
    profile_key: str,
    version: str | None = Query(None, description="Older version; default is the active one."),
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _ANY_ROLE,
):
    """Full profile content and its content hash."""
    if version is None:
        try:
            row, _ = await get_active_profile(db, profile_key)
        except PolicyProfileNotFoundError as exc:
            # A missing resource in the URL is a 404; ERR_POLICY_PROFILE_NOT_FOUND (422) is for
            # referencing an unknown profile inside a request body (e.g. creating an application).
            raise NotFoundError(exc.message, details=exc.details) from exc
    else:
        row, _ = await get_profile_version(db, profile_key, version)
    return {
        "profile_key": row.profile_key,
        "version": row.version,
        "is_active": row.is_active,
        "content_hash": row.content_hash,
        "loaded_at": row.loaded_at.isoformat(),
        "content": row.content,
    }
