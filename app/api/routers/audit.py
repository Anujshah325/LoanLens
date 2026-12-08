"""
app/api/routers/audit.py
------------------------
v2 Audit Ledger endpoints (M14, API_SPEC §2.6).
"""

import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.core.database import get_db
from app.core.rate_limit import limiter
from app.domain.enums import ReviewerRole
from app.repositories.reviewers_repo import Reviewer
from app.services.audit_service import (
    get_application_audit,
    verify_application_audit,
    verify_events_chain,
)

router = APIRouter(tags=["audit"])
_AUDIT_ROLE_DEP = Depends(require_role(ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER))


@router.get("/audit/verify")
@limiter.limit("10/minute")
async def verify_audit_chain_v2(
    request: Request,
    from_seq: int = Query(1, ge=1, le=2**63 - 1),  # BIGINT sequence
    to_seq: int | None = Query(None, ge=1, le=2**63 - 1),
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _AUDIT_ROLE_DEP,
):
    """Verify the global append-only `audit_events` hash chain."""
    return await verify_events_chain(db, from_seq=from_seq, to_seq=to_seq)


@router.get("/applications/{application_id}/audit")
@limiter.limit("120/minute")
async def get_application_audit_events(
    request: Request,
    application_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _AUDIT_ROLE_DEP,
):
    """Return all audit events for an application in sequence order."""
    return await get_application_audit(db, application_id)


@router.get("/applications/{application_id}/audit/verify")
@limiter.limit("10/minute")
async def verify_application_audit_chain(
    request: Request,
    application_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    reviewer: Reviewer = _AUDIT_ROLE_DEP,
):
    """Verify the global chain through the application's latest event and return its events."""
    return await verify_application_audit(db, application_id)
