"""
app/api/routers/admin.py
------------------------
Reviewer administration endpoints (M02, API_SPEC §2.8).
All endpoints require ADMIN role.
"""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.database import get_db
from app.core.errors import ValidationFailedError
from app.core.rate_limit import limiter
from app.domain.enums import ReviewerRole
from app.repositories.reviewers_repo import Reviewer
from app.services.audit_service import Actor
from app.services.reviewer_service import (
    create_reviewer,
    deactivate_reviewer,
    get_reviewers_page,
    rotate_key,
)

router = APIRouter(prefix="/admin", tags=["admin"])


class CreateReviewerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    role: ReviewerRole


def _serialize_reviewer(reviewer: Reviewer) -> dict:
    return {
        "id": str(reviewer.id),
        "display_name": reviewer.display_name,
        "email": reviewer.email,
        "role": reviewer.role,
        "is_active": reviewer.is_active,
        "created_at": reviewer.created_at.isoformat(),
        "last_used_at": reviewer.last_used_at.isoformat() if reviewer.last_used_at else None,
        "deactivated_at": (
            reviewer.deactivated_at.isoformat() if reviewer.deactivated_at else None
        ),
    }


def _parse_cursor(cursor: str | None) -> tuple[datetime | None, uuid.UUID | None]:
    if not cursor:
        return None, None
    try:
        ts_str, id_str = cursor.split("|", 1)
        return datetime.fromisoformat(ts_str), uuid.UUID(id_str)
    except ValueError as exc:
        raise ValidationFailedError("Invalid pagination cursor.") from exc


@router.post("/reviewers", status_code=201)
@limiter.limit("10/minute")
async def admin_create_reviewer(
    request: Request,
    body: CreateReviewerRequest,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    actor_reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN)),  # noqa: B008
):
    """Create a new reviewer and return its plaintext API key once."""
    reviewer, plaintext_key = await create_reviewer(
        db,
        actor=Actor.reviewer(actor_reviewer.id),
        display_name=body.display_name,
        email=body.email,
        role=body.role,
    )
    return {**_serialize_reviewer(reviewer), "api_key": plaintext_key}


@router.get("/reviewers")
@limiter.limit("120/minute")
async def admin_list_reviewers(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None),
    db: AsyncSession = Depends(get_db),  # noqa: B008
    actor_reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN)),  # noqa: B008
):
    """List reviewers (never exposes API keys or hashes)."""
    cursor_ts, cursor_id = _parse_cursor(cursor)
    rows, next_cursor = await get_reviewers_page(
        db, limit=limit, cursor_created_at=cursor_ts, cursor_id=cursor_id
    )
    return {
        "items": [_serialize_reviewer(r) for r in rows],
        "next_cursor": next_cursor,
    }


@router.post("/reviewers/{reviewer_id}/rotate-key")
@limiter.limit("10/minute")
async def admin_rotate_reviewer_key(
    request: Request,
    reviewer_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    actor_reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN)),  # noqa: B008
):
    """Rotate a reviewer's API key; returns the new key once and invalidates the old key."""
    reviewer, plaintext_key = await rotate_key(
        db,
        actor=Actor.reviewer(actor_reviewer.id),
        reviewer_id=reviewer_id,
    )
    return {**_serialize_reviewer(reviewer), "api_key": plaintext_key}


@router.post("/reviewers/{reviewer_id}/deactivate")
@limiter.limit("10/minute")
async def admin_deactivate_reviewer(
    request: Request,
    reviewer_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    actor_reviewer: Reviewer = Depends(require_role(ReviewerRole.ADMIN)),  # noqa: B008
):
    """Deactivate a reviewer account (last active ADMIN cannot be deactivated)."""
    reviewer = await deactivate_reviewer(
        db,
        actor=Actor.reviewer(actor_reviewer.id),
        reviewer_id=reviewer_id,
    )
    return _serialize_reviewer(reviewer)
