"""Unit and HTTP tests for Identity & Access (M02, P0-03)."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_current_reviewer, require_role
from app.api.errors import register_error_handlers
from app.api.routers.admin import router as admin_router
from app.api.routers.audit import router as audit_v2_router
from app.api.routes import router as legacy_router
from app.core.database import get_db
from app.core.errors import ForbiddenError, InvalidApiKeyError, InvalidStateError
from app.domain.enums import AuditEventType, ReviewerRole
from app.repositories.reviewers_repo import Reviewer
from app.services.audit_service import Actor
from app.services.reviewer_service import (
    authenticate,
    bootstrap_admin_if_needed,
    check_segregation_of_duties,
    create_reviewer,
    deactivate_reviewer,
    generate_api_key,
    hash_api_key,
    rotate_key,
)


def _make_reviewer(
    *,
    role: ReviewerRole = ReviewerRole.ADMIN,
    is_active: bool = True,
    key: str | None = None,
    last_used_at: datetime | None = None,
) -> tuple[Reviewer, str]:
    plaintext, prefix, key_hash = generate_api_key()
    if key is not None:
        plaintext = key
        prefix = key[:12]
        key_hash = hash_api_key(key)
    rev = Reviewer(
        id=uuid.uuid4(),
        display_name=f"test-{role.lower()}",
        email=f"{role.lower()}@example.com",
        role=str(role),
        api_key_prefix=prefix,
        api_key_hash=key_hash,
        is_active=is_active,
        created_at=datetime.now(UTC),
        last_used_at=last_used_at,
    )
    return rev, plaintext


def _mock_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()

    @asynccontextmanager
    async def _begin_nested():
        yield

    db.begin_nested = _begin_nested
    return db


def test_generate_api_key_format():
    key, prefix, key_hash = generate_api_key()
    assert key.startswith("ll_")
    assert len(key) == 43
    assert prefix == key[:12]
    assert len(key_hash) == 64
    assert hash_api_key(key) == key_hash


@pytest.mark.asyncio
async def test_authenticate_rejects_unknown_wrong_and_inactive_keys():
    db = _mock_db()
    rev, key = _make_reviewer(role=ReviewerRole.UNDERWRITER, is_active=True)

    # Unknown key
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=None,
    ):
        with pytest.raises(InvalidApiKeyError):
            await authenticate(db, "ll_unknown_key_12345678901234567890")

    # Wrong key with matching prefix
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        with pytest.raises(InvalidApiKeyError):
            await authenticate(db, key[:12] + "wrong_suffix_123456789012345678")

    # Inactive reviewer
    rev.is_active = False
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        with pytest.raises(InvalidApiKeyError):
            await authenticate(db, key)


@pytest.mark.asyncio
async def test_authenticate_throttles_last_used_at():
    db = _mock_db()
    recent = datetime.now(UTC) - timedelta(seconds=10)
    rev, key = _make_reviewer(last_used_at=recent)

    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        authed = await authenticate(db, key)

    assert authed is rev
    db.commit.assert_not_awaited()

    # Stale last_used_at triggers update + commit
    rev.last_used_at = datetime.now(UTC) - timedelta(minutes=2)
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        await authenticate(db, key)

    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_rotate_and_deactivate_emit_audit_without_secrets():
    db = _mock_db()
    actor = Actor.system("test")

    with (
        patch("app.services.reviewer_service.insert_reviewer", new_callable=AsyncMock),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        reviewer, key = await create_reviewer(
            db,
            actor=actor,
            display_name="Anita",
            email="anita@example.com",
            role=ReviewerRole.UNDERWRITER,
        )

    assert key.startswith("ll_")
    assert reviewer.api_key_prefix == key[:12]
    assert reviewer.api_key_hash == hash_api_key(key)
    mock_audit.assert_awaited_once()
    audit_kwargs = mock_audit.call_args.kwargs
    assert audit_kwargs["event_type"] == AuditEventType.REVIEWER_CREATED
    assert key not in str(audit_kwargs["payload"])
    assert reviewer.api_key_hash not in str(audit_kwargs["payload"])

    # Rotation replaces prefix+hash immediately
    old_hash = reviewer.api_key_hash
    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_id",
            new_callable=AsyncMock,
            return_value=reviewer,
        ),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        _, new_key = await rotate_key(db, actor=actor, reviewer_id=reviewer.id)

    assert new_key != key
    assert reviewer.api_key_hash != old_hash
    assert reviewer.api_key_hash == hash_api_key(new_key)
    assert mock_audit.call_args.kwargs["event_type"] == AuditEventType.API_KEY_ROTATED
    assert new_key not in str(mock_audit.call_args.kwargs["payload"])


@pytest.mark.asyncio
async def test_last_admin_cannot_be_deactivated():
    db = _mock_db()
    admin, _ = _make_reviewer(role=ReviewerRole.ADMIN)

    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_id",
            new_callable=AsyncMock,
            return_value=admin,
        ),
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=0,
        ),
    ):
        with pytest.raises(InvalidStateError, match="last active ADMIN"):
            await deactivate_reviewer(db, actor=Actor.system("test"), reviewer_id=admin.id)

    # Succeeds when another active admin exists
    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_id",
            new_callable=AsyncMock,
            return_value=admin,
        ),
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        res = await deactivate_reviewer(db, actor=Actor.system("test"), reviewer_id=admin.id)

    assert res.is_active is False
    assert res.deactivated_at is not None
    assert mock_audit.call_args.kwargs["event_type"] == AuditEventType.REVIEWER_DEACTIVATED


@pytest.mark.asyncio
async def test_bootstrap_admin_is_idempotent():
    db = _mock_db()
    bootstrap_key = "test-key-not-secret-0000000000000000000000"

    # Creates admin when none exists
    with (
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("app.services.reviewer_service.insert_reviewer", new_callable=AsyncMock) as mock_ins,
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        created = await bootstrap_admin_if_needed(db, bootstrap_key)

    assert created is not None
    assert created.role == "ADMIN"
    assert created.display_name == "bootstrap-admin"
    mock_ins.assert_awaited_once()
    assert mock_audit.call_args.kwargs["actor"] == Actor.system("bootstrap")

    # Idempotent when an active admin already exists
    with (
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch("app.services.reviewer_service.insert_reviewer", new_callable=AsyncMock) as mock_ins,
    ):
        second = await bootstrap_admin_if_needed(db, bootstrap_key)

    assert second is None
    mock_ins.assert_not_awaited()


def test_segregation_of_duties():
    creator_id = uuid.uuid4()
    uw, _ = _make_reviewer(role=ReviewerRole.UNDERWRITER)
    admin, _ = _make_reviewer(role=ReviewerRole.ADMIN)

    check_segregation_of_duties(uw, creator_id)

    with pytest.raises(ForbiddenError):
        check_segregation_of_duties(uw, uw.id)
    with pytest.raises(ForbiddenError):
        check_segregation_of_duties(admin, creator_id)


@pytest.mark.asyncio
async def test_http_auth_401_403_and_role_matrix():
    test_app = FastAPI()
    register_error_handlers(test_app)
    test_app.include_router(admin_router, prefix="/api/v1")
    test_app.include_router(audit_v2_router, prefix="/api/v1")
    test_app.include_router(legacy_router, prefix="/api/v1")

    uw_dep = Depends(require_role(ReviewerRole.UNDERWRITER))

    @test_app.get("/uw-only")
    async def uw_only(reviewer: Reviewer = uw_dep):
        return {"id": str(reviewer.id)}

    async def _override_db():
        yield _mock_db()

    test_app.dependency_overrides[get_db] = _override_db

    # 401 when X-API-Key missing
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        r_missing = await ac.get("/api/v1/admin/reviewers")
    assert r_missing.status_code == 401
    assert r_missing.json()["error"]["code"] == "ERR_UNAUTHENTICATED"

    # 403 ERR_INVALID_API_KEY when key invalid
    with patch(
        "app.api.deps.authenticate",
        new_callable=AsyncMock,
        side_effect=InvalidApiKeyError("Invalid API key."),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
            r_invalid = await ac.get(
                "/api/v1/admin/reviewers", headers={"X-API-Key": "ll_bad_key_123456"}
            )
    assert r_invalid.status_code == 403
    assert r_invalid.json()["error"]["code"] == "ERR_INVALID_API_KEY"

    # Role matrix checks
    intake_rev, _ = _make_reviewer(role=ReviewerRole.INTAKE)
    uw_rev, _ = _make_reviewer(role=ReviewerRole.UNDERWRITER)
    admin_rev, _ = _make_reviewer(role=ReviewerRole.ADMIN)

    # INTAKE cannot access admin or audit verify or resume
    test_app.dependency_overrides[get_current_reviewer] = lambda: intake_rev
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        assert (await ac.get("/api/v1/admin/reviewers")).status_code == 403
        assert (await ac.get("/api/v1/audit/verify")).status_code == 403
        assert (
            await ac.post("/api/v1/workflows/t1/resume", json={"decision": "APPROVED"})
        ).status_code == 403

    # UNDERWRITER cannot access admin or document upload
    test_app.dependency_overrides[get_current_reviewer] = lambda: uw_rev
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        assert (await ac.get("/api/v1/admin/reviewers")).status_code == 403
        assert (
            await ac.post("/api/v1/documents/presigned-url", json={"borrower_id": "B-1"})
        ).status_code == 403
        assert (await ac.get("/uw-only")).status_code == 200

    # ADMIN cannot record decisions, can manage reviewers
    test_app.dependency_overrides[get_current_reviewer] = lambda: admin_rev
    with patch(
        "app.api.routers.admin.get_reviewers_page",
        new_callable=AsyncMock,
        return_value=([admin_rev], None),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
            assert (
                await ac.post("/api/v1/workflows/t1/resume", json={"decision": "APPROVED"})
            ).status_code == 403
            r_list = await ac.get("/api/v1/admin/reviewers")
            assert r_list.status_code == 200
            items = r_list.json()["items"]
            assert len(items) == 1
            assert "api_key" not in items[0]
            assert "api_key_hash" not in items[0]


@pytest.mark.asyncio
async def test_admin_router_create_rotate_deactivate():
    test_app = FastAPI()
    register_error_handlers(test_app)
    test_app.include_router(admin_router, prefix="/api/v1")

    admin_rev, _ = _make_reviewer(role=ReviewerRole.ADMIN)
    created_rev, created_key = _make_reviewer(role=ReviewerRole.INTAKE)

    async def _override_db():
        yield _mock_db()

    test_app.dependency_overrides[get_db] = _override_db
    test_app.dependency_overrides[get_current_reviewer] = lambda: admin_rev

    with (
        patch(
            "app.api.routers.admin.create_reviewer",
            new_callable=AsyncMock,
            return_value=(created_rev, created_key),
        ),
        patch(
            "app.api.routers.admin.rotate_key",
            new_callable=AsyncMock,
            return_value=(created_rev, "ll_new_key_not_secret_12345678901234567890"),
        ),
        patch(
            "app.api.routers.admin.deactivate_reviewer",
            new_callable=AsyncMock,
            return_value=created_rev,
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
            r_create = await ac.post(
                "/api/v1/admin/reviewers",
                json={"display_name": "Intake LOS", "role": "INTAKE"},
            )
            r_rot = await ac.post(f"/api/v1/admin/reviewers/{created_rev.id}/rotate-key")
            r_deact = await ac.post(f"/api/v1/admin/reviewers/{created_rev.id}/deactivate")

    assert r_create.status_code == 201
    assert r_create.json()["api_key"] == created_key
    assert r_rot.status_code == 200
    assert r_rot.json()["api_key"].startswith("ll_new_key")
    assert r_deact.status_code == 200
