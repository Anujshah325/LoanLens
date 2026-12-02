"""
app/api/deps.py
---------------
FastAPI authentication and role-based authorization dependencies (M02).
"""

from collections.abc import Awaitable, Callable

from fastapi import Depends, Security
from fastapi.security.api_key import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import ForbiddenError, UnauthenticatedError
from app.domain.enums import ReviewerRole
from app.repositories.reviewers_repo import Reviewer
from app.services.reviewer_service import authenticate

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def get_current_reviewer(
    api_key: str | None = Security(api_key_header),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> Reviewer:
    """Resolve and authenticate the caller from X-API-Key."""
    if not api_key:
        raise UnauthenticatedError(
            "Missing API Key. Include 'X-API-Key' in your request headers."
        )
    return await authenticate(db, api_key)


def require_role(*roles: ReviewerRole) -> Callable[..., Awaitable[Reviewer]]:
    """Build a FastAPI dependency that restricts access to the given ReviewerRole(s)."""
    allowed = {str(role) for role in roles}

    async def _check_role(
        reviewer: Reviewer = Depends(get_current_reviewer),  # noqa: B008
    ) -> Reviewer:
        if reviewer.role not in allowed:
            raise ForbiddenError(
                f"Role '{reviewer.role}' is not permitted to perform this action.",
                details={"required_roles": sorted(allowed), "actual_role": reviewer.role},
            )
        return reviewer

    return _check_role
