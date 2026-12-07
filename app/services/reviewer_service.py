"""
app/services/reviewer_service.py
--------------------------------
Reviewer account management, API key lifecycle, and authentication (M02).
"""

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    ForbiddenError,
    InvalidApiKeyError,
    InvalidStateError,
    NotFoundError,
)
from app.core.middleware import get_request_id
from app.domain.enums import AuditEventType, ReviewerRole
from app.repositories.reviewers_repo import (
    Reviewer,
    count_active_admins,
    get_reviewer_by_email,
    get_reviewer_by_id,
    get_reviewer_by_prefix,
    insert_reviewer,
    list_reviewers,
)
from app.services.audit_service import Actor, append_event

logger = logging.getLogger(__name__)

_KEY_PREFIX_LEN = 12
_LAST_USED_THROTTLE = timedelta(minutes=1)
_MIN_BOOTSTRAP_KEY_LEN = 32
_DEV_OPERATOR_PROFILES: dict[ReviewerRole, tuple[str, str]] = {
    ReviewerRole.INTAKE: ("Dev Intake Officer", "dev-intake@loanlens.local"),
    ReviewerRole.UNDERWRITER: ("Dev Underwriter", "dev-underwriter@loanlens.local"),
    ReviewerRole.ADMIN: ("Dev Admin", "dev-admin@loanlens.local"),
}
# Dev quick-login only (D-061/D-064): the plaintext key last issued per role, kept in this
# process's memory so a second tab re-uses it instead of rotating the first tab's key away.
# Never persisted; a restart (or another worker process) simply issues and caches a new key.
_dev_session_keys: dict[ReviewerRole, str] = {}


def _reusable_dev_key(reviewer: Reviewer | None, role: ReviewerRole) -> str | None:
    """The cached key if it is still this active reviewer's current key for `role`."""
    key = _dev_session_keys.get(role)
    if key is None or reviewer is None:
        return None
    if not reviewer.is_active or reviewer.role != str(role):
        return None
    if not hmac.compare_digest(hash_api_key(key), reviewer.api_key_hash or ""):
        return None  # rotated elsewhere (admin API, another process): issue a fresh one
    return key


def hash_api_key(api_key: str) -> str:
    """Compute SHA-256 hex digest of an API key."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Generate (plaintext_key, prefix_12, sha256_hex). Key = 'll_' + 40 url-safe chars."""
    plaintext = "ll_" + secrets.token_urlsafe(30)
    return plaintext, plaintext[:_KEY_PREFIX_LEN], hash_api_key(plaintext)


async def authenticate(db: AsyncSession, api_key: str) -> Reviewer:
    """
    Validate an X-API-Key against `reviewers` using prefix lookup + constant-time
    SHA-256 hash comparison. Updates `last_used_at` at most once per minute.
    """
    if len(api_key) < _KEY_PREFIX_LEN:
        logger.warning(
            "Authentication failed: malformed key",
            extra={"request_id": get_request_id()},
        )
        raise InvalidApiKeyError("Invalid API key.")

    prefix = api_key[:_KEY_PREFIX_LEN]
    reviewer = await get_reviewer_by_prefix(db, prefix)
    if reviewer is None:
        logger.warning(
            "Authentication failed: unknown key",
            extra={"request_id": get_request_id()},
        )
        raise InvalidApiKeyError("Invalid API key.")

    presented_hash = hash_api_key(api_key)
    if not hmac.compare_digest(presented_hash, reviewer.api_key_hash):
        logger.warning(
            "Authentication failed for reviewer %s (%s): key mismatch",
            reviewer.id,
            reviewer.role,
            extra={"request_id": get_request_id()},
        )
        raise InvalidApiKeyError("Invalid API key.")

    if not reviewer.is_active:
        logger.warning(
            "Authentication failed for reviewer %s (%s): inactive",
            reviewer.id,
            reviewer.role,
            extra={"request_id": get_request_id()},
        )
        raise InvalidApiKeyError("Reviewer account is inactive.")

    now = datetime.now(UTC)
    if reviewer.last_used_at is None or (now - reviewer.last_used_at) >= _LAST_USED_THROTTLE:
        reviewer.last_used_at = now
        await db.commit()

    return reviewer


async def create_reviewer(
    db: AsyncSession,
    *,
    actor: Actor,
    display_name: str,
    email: str | None,
    role: ReviewerRole,
) -> tuple[Reviewer, str]:
    """Create a reviewer, emit REVIEWER_CREATED audit event, and return (Reviewer, key)."""
    now = datetime.now(UTC)
    for attempt in range(3):
        plaintext_key, prefix, key_hash = generate_api_key()
        reviewer = Reviewer(
            id=uuid.uuid4(),
            display_name=display_name,
            email=email,
            role=str(role),
            api_key_prefix=prefix,
            api_key_hash=key_hash,
            is_active=True,
            created_at=now,
        )
        try:
            async with db.begin_nested():
                await insert_reviewer(db, reviewer)
            break
        except IntegrityError as exc:
            # Retry only if prefix collided; re-raise email uniqueness violations.
            if attempt == 2 or "uq_reviewers_email" in str(exc):
                raise InvalidStateError("Reviewer with this email already exists.") from exc

    await append_event(
        db,
        event_type=AuditEventType.REVIEWER_CREATED,
        actor=actor,
        payload={"reviewer_id": str(reviewer.id), "role": str(reviewer.role)},
    )
    await db.commit()
    return reviewer, plaintext_key


async def rotate_key(
    db: AsyncSession,
    *,
    actor: Actor,
    reviewer_id: uuid.UUID,
) -> tuple[Reviewer, str]:
    """Issue a new API key for a reviewer; invalidates the old key immediately."""
    reviewer = await get_reviewer_by_id(db, reviewer_id)
    if reviewer is None:
        raise NotFoundError(
            f"Reviewer '{reviewer_id}' not found.",
            details={"reviewer_id": str(reviewer_id)},
        )
    if not reviewer.is_active:
        raise InvalidStateError(
            "Cannot rotate API key for an inactive reviewer.",
            details={"reviewer_id": str(reviewer_id)},
        )

    plaintext_key, prefix, key_hash = generate_api_key()
    reviewer.api_key_prefix = prefix
    reviewer.api_key_hash = key_hash

    await append_event(
        db,
        event_type=AuditEventType.API_KEY_ROTATED,
        actor=actor,
        payload={"reviewer_id": str(reviewer.id), "role": str(reviewer.role)},
    )
    await db.commit()
    return reviewer, plaintext_key


async def deactivate_reviewer(
    db: AsyncSession,
    *,
    actor: Actor,
    reviewer_id: uuid.UUID,
) -> Reviewer:
    """Deactivate a reviewer, protecting against deactivating the last active ADMIN."""
    reviewer = await get_reviewer_by_id(db, reviewer_id)
    if reviewer is None:
        raise NotFoundError(
            f"Reviewer '{reviewer_id}' not found.",
            details={"reviewer_id": str(reviewer_id)},
        )
    if not reviewer.is_active:
        raise InvalidStateError(
            "Reviewer is already inactive.",
            details={"reviewer_id": str(reviewer_id)},
        )

    if reviewer.role == str(ReviewerRole.ADMIN):
        remaining_admins = await count_active_admins(db, exclude_id=reviewer.id)
        if remaining_admins == 0:
            raise InvalidStateError(
                "Cannot deactivate the last active ADMIN reviewer.",
                details={"reviewer_id": str(reviewer_id)},
            )

    reviewer.is_active = False
    reviewer.deactivated_at = datetime.now(UTC)

    await append_event(
        db,
        event_type=AuditEventType.REVIEWER_DEACTIVATED,
        actor=actor,
        payload={"reviewer_id": str(reviewer.id), "role": str(reviewer.role)},
    )
    await db.commit()
    return reviewer


async def get_reviewers_page(
    db: AsyncSession,
    *,
    limit: int = 50,
    cursor_created_at: datetime | None = None,
    cursor_id: uuid.UUID | None = None,
) -> tuple[list[Reviewer], str | None]:
    """Return a page of reviewers plus an opaque next_cursor if more rows exist."""
    rows = await list_reviewers(
        db,
        limit=limit + 1,
        cursor_created_at=cursor_created_at,
        cursor_id=cursor_id,
    )
    next_cursor: str | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = f"{last.created_at.isoformat()}|{last.id}"
    return rows, next_cursor


async def bootstrap_admin_if_needed(db: AsyncSession, bootstrap_key: str | None) -> Reviewer | None:
    """
    Create a bootstrap ADMIN reviewer on startup if no active ADMIN exists and
    BOOTSTRAP_ADMIN_API_KEY (>= 32 chars) is configured. Idempotent.
    """
    if await count_active_admins(db) > 0:
        return None

    if not bootstrap_key or len(bootstrap_key) < _MIN_BOOTSTRAP_KEY_LEN:
        logger.warning(
            "No active ADMIN reviewer exists and BOOTSTRAP_ADMIN_API_KEY (>= 32 chars) "
            "is not configured; admin endpoints cannot be used until bootstrapped."
        )
        return None

    reviewer = Reviewer(
        id=uuid.uuid4(),
        display_name="bootstrap-admin",
        email=None,
        role=str(ReviewerRole.ADMIN),
        api_key_prefix=bootstrap_key[:_KEY_PREFIX_LEN],
        api_key_hash=hash_api_key(bootstrap_key),
        is_active=True,
        created_at=datetime.now(UTC),
    )
    await insert_reviewer(db, reviewer)
    await append_event(
        db,
        event_type=AuditEventType.REVIEWER_CREATED,
        actor=Actor.system("bootstrap"),
        payload={"reviewer_id": str(reviewer.id), "role": str(ReviewerRole.ADMIN)},
    )
    await db.commit()
    logger.warning(
        "Created bootstrap ADMIN reviewer %s. Rotate this bootstrap key immediately "
        "via POST /api/v1/admin/reviewers/{id}/rotate-key.",
        reviewer.id,
    )
    return reviewer


async def issue_dev_operator_session(
    db: AsyncSession, *, role: ReviewerRole
) -> tuple[Reviewer, str]:
    """
    Create or rotate a role-scoped local dev operator and issue a fresh ephemeral API key.

    Each role uses a distinct identity email so segregation of duties (D-024) between
    INTAKE creators and UNDERWRITER deciders remains intact in local development. Logging in
    again for a role re-uses that role's current key while this process issued it and it is
    still valid, so several tabs can share a role without logging each other out.
    """
    display_name, email = _DEV_OPERATOR_PROFILES[role]
    reviewer = await get_reviewer_by_email(db, email)
    reusable = _reusable_dev_key(reviewer, role)
    if reusable is not None:
        return reviewer, reusable

    now = datetime.now(UTC)
    plaintext_key, prefix, key_hash = generate_api_key()
    actor = Actor.system("dev-portal")
    created = False
    if reviewer is None:
        candidate = Reviewer(
            id=uuid.uuid4(),
            display_name=display_name,
            email=email,
            role=str(role),
            api_key_prefix=prefix,
            api_key_hash=key_hash,
            is_active=True,
            created_at=now,
        )
        try:
            async with db.begin_nested():
                await insert_reviewer(db, candidate)
            reviewer, created = candidate, True
        except IntegrityError:
            # A concurrent first login for this role created it (the savepoint rollback
            # discarded our row); rotate that reviewer's key instead.
            reviewer = await get_reviewer_by_email(db, email)
            if reviewer is None:
                raise
            reusable = _reusable_dev_key(reviewer, role)
            if reusable is not None:  # the winner's key is valid: share it, don't rotate
                await db.rollback()
                return reviewer, reusable
    if created:
        await append_event(
            db,
            event_type=AuditEventType.REVIEWER_CREATED,
            actor=actor,
            payload={
                "reviewer_id": str(reviewer.id),
                "role": str(role),
                "dev_login": True,
            },
        )
    else:
        reviewer.role = str(role)
        reviewer.is_active = True
        reviewer.deactivated_at = None
        reviewer.api_key_prefix = prefix
        reviewer.api_key_hash = key_hash
        await append_event(
            db,
            event_type=AuditEventType.API_KEY_ROTATED,
            actor=actor,
            payload={
                "reviewer_id": str(reviewer.id),
                "role": str(role),
                "dev_login": True,
            },
        )

    await db.commit()
    _dev_session_keys[role] = plaintext_key
    return reviewer, plaintext_key


def check_segregation_of_duties(
    reviewer: Reviewer, application_created_by: uuid.UUID | None
) -> None:
    """
    Enforce D-024: only UNDERWRITER may decide, and the creator of an application
    cannot decide it.
    """
    if reviewer.role != str(ReviewerRole.UNDERWRITER):
        raise ForbiddenError("Only an UNDERWRITER reviewer may record a decision.")
    if application_created_by is not None and application_created_by == reviewer.id:
        raise ForbiddenError(
            "Segregation of duties violation: the creator of an application cannot decide it."
        )


def serialize_reviewer(reviewer: Reviewer) -> dict[str, object]:
    """Serialize a Reviewer ORM instance for safe public/API responses (no key hashes)."""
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
